"""Session-owned wall-clock event execution and observation completion."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nika.execution.fault_inject import (
    PreparedFailure,
    prepare_failure,
    session_failure,
    validate_failure_effect,
)
from nika.execution.schedule_journal import journal_event
from nika.execution.schedule_owner import (
    _RUNNERS as _RUNNERS,
)
from nika.execution.schedule_owner import (
    _RUNNERS_LOCK as _RUNNERS_LOCK,
)
from nika.execution.schedule_owner import (
    ScheduleError as ScheduleError,
)
from nika.execution.schedule_owner import (
    _process_start as _process_start,
)
from nika.execution.schedule_owner import (
    cancel_session_schedule as cancel_session_schedule,
)
from nika.execution.schedule_owner import (
    claim_runner as claim_runner,
)
from nika.execution.schedule_owner import (
    release_runner as release_runner,
)
from nika.execution.schedule_owner import (
    scheduler_for as scheduler_for,
)
from nika.execution.schedule_owner import (
    write_schedule_owner as write_schedule_owner,
)
from nika.failures.rca import FailureGroundTruth, RootCause, canonical_root_causes
from nika.failures.rca.materialize import assert_root_causes_match
from nika.schedule import Burst, Schedule, ScheduledAction
from nika.traffic.workload import Workload
from nika.utils.logger import bind_session_dir, log_event
from nika.utils.session import Session
from nika.utils.session_artifacts import FAILURE_NAME_KEY, json_safe, write_json_atomic
from nika.utils.session_log_summaries import summarize_injection


class SessionScheduler:
    """One plan, clock, cancellation scope, and journal for an explicit session."""

    def __init__(
        self,
        session_id: str,
        schedule: Schedule,
        *,
        traffic: Any = None,
        expected_root_causes: list | None = None,
        restored: bool = False,
    ):
        self.session = Session().load_running_session(session_id=session_id)
        self.session_id = session_id
        self.directory = Path(self.session.session_dir)
        self.plan = schedule
        self.traffic = traffic
        self.expected_root_causes = expected_root_causes
        self.restored = restored
        self._initial_failure: PreparedFailure | None = None
        self._initial_futures: list[Any] = []
        self.cancelled = threading.Event()
        self.complete = threading.Event()
        self._agent_dispatch_ready = threading.Event()
        self._changed = threading.Condition()
        self._revision = 0
        self._journal_lock = threading.RLock()
        self._close_lock = threading.Lock()
        self._closed = False
        self._error: BaseException | None = None
        self._thread: threading.Thread | None = None
        self._pool: ThreadPoolExecutor | None = None
        self._prepared: dict[tuple[int, int], PreparedFailure] = {}
        self._active: dict[tuple[int, int], None] = {}
        self._scopes: dict[tuple[int, int], set[str]] = {}
        self._recovered_at: dict[tuple[int, int], float] = {}
        self._failure_ids: dict[tuple[int, int], int] = {}
        self._locks: dict[str, threading.RLock] = {}
        self._truth: dict[tuple[str, str], Any] = {}
        self._domains: dict[str, str] = {}
        self._bursts: dict[tuple[int, int], Any] = {}
        self._background_started = False
        self._workloads: dict[str, tuple[Workload, dict]] = {}
        self._dispatched: set[ScheduledAction] = set()
        self._cancelled_logged: set[ScheduledAction] = set()
        self.t0 = 0.0

    def prepare(self) -> None:
        """Validate capabilities, resolve targets, and prepare before starting time."""
        with self._close_lock:
            if self._closed or self.cancelled.is_set():
                raise ScheduleError("This schedule has already closed")
            self._prepare()

    def _prepare(self) -> None:
        from nika.failures.context import init_failure
        from nika.remote.config import is_remote_enabled

        if is_remote_enabled():
            raise ValueError("Scheduled trials require a local lab controller")
        write_schedule_owner(self.directory, self.session_id)
        self.net_env, self.runtime = init_failure(
            self.session.scenario_name, **self.session.scenario_params
        )
        static = self.plan.static
        if self.restored and not static:
            raise ScheduleError("Restored injections require persistent initial events")
        if static and self.plan.events:
            self._initial_failure = self._prepare_initial()
        self._prepare_actions()
        self._publish_schedule()

    def _prepare_initial(self) -> PreparedFailure:
        events = self.plan.events
        names = self._initial_names()
        if self.restored:
            from nika.execution.presence import bound_injected_failure

            bound = bound_injected_failure(self.session_id)
            if bound is None:
                raise ScheduleError("Restored injection instances are unavailable")
            return PreparedFailure(*bound)
        if len(set(names)) != len(names):
            from nika.failures.multi import MultiFault

            # The same failure may target several devices. Key each input by
            # event before resolving it so the last target cannot overwrite others.
            multi = session_failure(self.session, names)
            assert isinstance(multi, MultiFault)
            labels = [
                f"{summarize_injection(name, resolved_params=e.inject)} [{i + 1}]"
                for i, (name, e) in enumerate(zip(names, events, strict=True))
            ]
            inputs = [e.inject for e in events]
            return PreparedFailure(multi, multi.resolve_events(labels, inputs))
        overrides = (
            events[0].inject
            if len(names) == 1
            else {name: event.inject for name, event in zip(names, events, strict=True)}
        )
        return prepare_failure(self.session, names, overrides)

    def _initial_names(self) -> list[str]:
        names = [
            event.failure for event in self.plan.events if event.failure is not None
        ]
        if len(names) != len(self.plan.events):
            raise ScheduleError("Static events require a failure")
        return names

    def _register_injection(
        self,
        action: ScheduledAction,
        failure: str,
        prepared: PreparedFailure,
        existing: list[dict] | None,
    ) -> None:
        key = (action.event_index, action.occurrence_index)
        self._prepared[key] = prepared
        position = dict(
            event_index=action.event_index,
            occurrence_index=action.occurrence_index,
        )
        if existing is not None:
            matches = [
                i
                for i, row in enumerate(existing)
                if row.get(FAILURE_NAME_KEY) == failure
            ]
            if len(matches) != 1:
                raise ScheduleError(
                    "Restored failure records do not match the initial events"
                )
            self._failure_ids[key] = matches[0]
            self.session.store.update_failure_injection(
                self.session_id,
                matches[0],
                {
                    "session_id": self.session_id,
                    **position,
                    "restored": True,
                },
            )
        else:
            self._failure_ids[key] = self.session.store.create_failure_injection(
                prepared.pending_record(self.session, failure, **position)
            )

    def _reserve_scopes(
        self,
        action: ScheduledAction,
        scopes: set[str],
        duration: float | None,
        busy_until: dict[str, float],
    ) -> None:
        key = (action.event_index, action.occurrence_index)
        self._scopes[key] = scopes
        if not self.plan.static:
            overlap = [
                scope for scope in scopes if busy_until.get(scope, 0) > action.at
            ]
            if overlap:
                raise ValueError(f"Scheduled failures overlap on {sorted(overlap)}")
            end = action.at + duration if duration is not None else float("inf")
            busy_until.update(dict.fromkeys(scopes, end))
        for scope in scopes:
            self._locks.setdefault(scope, threading.RLock())

    def _prepare_business(self) -> None:
        if self.plan.activates("business"):
            workload = self.net_env.business_workload()
            if workload is None or not any(
                p.traffic_source for p in workload.processes
            ):
                raise ValueError("This environment declares no business workload")
            self._workloads["business"] = (
                workload,
                {"process_count": len(workload.processes)},
            )

    def _prepare_background(self) -> None:
        if self.plan.activates("background"):
            from nika.traffic.profiles import (
                normalize_traffic,
                prepare_background_traffic,
            )

            profile = normalize_traffic(self.traffic)
            if profile is None:
                raise ValueError(
                    "Scheduled background activation requires a traffic profile"
                )
            effective, workload = prepare_background_traffic(self.net_env, profile)
            self._workloads["background"] = (
                workload,
                {"traffic_effective": effective.case_value()},
            )

    def _prepare_actions(self) -> None:
        if self.runtime is None:
            raise ScheduleError("Scheduled events require a live runtime")
        parts = self._initial_failure.parts() if self._initial_failure else []
        existing = None
        if self.restored:
            # Injection IDs refer to insertion order, not the newest-first list view.
            existing = self.session.store.get_session(self.session_id)[
                "failure_injections"
            ]
        self._prepare_business()
        # Actions are ordered by start time. Only the last end per scope can overlap.
        busy_until: dict[str, float] = {}
        expected: dict[tuple[str, str], RootCause] = {}
        materialized_events = list(self.plan.events)
        for action in self.plan.actions():
            if action.stopping:
                continue
            event = self.plan.events[action.event_index]
            key = (action.event_index, action.occurrence_index)
            if event.failure:
                prepared = (
                    parts[action.event_index]
                    if parts
                    else prepare_failure(self.session, [event.failure], event.inject)
                )
                if not prepared.failure.is_compatible(
                    self.session.scenario_name,
                    self.session.scenario_params.get("device_profile"),
                    backend=self.runtime.backend,
                ):
                    raise ValueError(
                        f"Scheduled failure {event.failure!r} is incompatible with this deployment"
                    )
                truth = prepared.failure.get_ground_truth()
                self._domains[event.failure] = truth.failure_domain
                if event.root_causes is not None:
                    assert_root_causes_match(truth, event.root_causes)
                if self.expected_root_causes is not None:
                    expected.update(
                        (cause.pair_key(), cause) for cause in truth.root_causes
                    )
                materialized_events[action.event_index] = event.model_copy(
                    update={"root_causes": canonical_root_causes(truth.root_causes)}
                )
                scopes = {cause.resource_id for cause in truth.root_causes}
                if not scopes:
                    raise ValueError(
                        f"Scheduled failure {event.failure!r} has no resolved mutation scope"
                    )
                self._register_injection(action, event.failure, prepared, existing)
                self._reserve_scopes(action, scopes, event.duration, busy_until)
            elif isinstance(event.traffic, Burst):
                from nika.traffic.burst import BurstTrafficGenerator

                generator = BurstTrafficGenerator(self.runtime)
                self._bursts[key] = generator.prepare(
                    sources=event.traffic.sources,
                    destination=event.traffic.destination,
                    protocol=event.traffic.protocol,
                    seed=event.traffic.seed
                    + action.event_index * 10000
                    + action.occurrence_index,
                )
        self._prepare_background()
        self.plan = self.plan.model_copy(update={"events": materialized_events})
        if self.expected_root_causes is not None:
            assert_root_causes_match(
                FailureGroundTruth(
                    is_anomaly=bool(expected),
                    root_causes=list(expected.values()),
                ),
                self.expected_root_causes,
            )

    def _publish_schedule(self) -> None:
        static = self.plan.static
        from nika.incident import HEALTHY_FAILURE, diagnosis_prompt

        names = list(dict.fromkeys(e.failure for e in self.plan.events if e.failure))
        description = (
            self._initial_failure.failure.get_task_description()
            if self._initial_failure
            else diagnosis_prompt(self.net_env.get_info())
        )
        if not static:
            description += (
                "\n\nObserve network changes during this task."
                "\nReport faults observed over time, including faults that recover."
            )
        schedule = self.plan.case_value()
        self.session.update_session(
            schedule=schedule,
            failure_names=names or ([HEALTHY_FAILURE] if static else []),
            task_description=description,
            failure_domain=self._domains[names[0]]
            if len(names) == 1
            else "multiple_faults"
            if names
            else "",
        )
        self._write_truth()
        write_json_atomic(self.directory / "schedule.json", schedule)

    def _write_truth(self) -> None:
        fault_types = {cause.fault_type for cause in self._truth.values()}
        gt = FailureGroundTruth(
            is_anomaly=bool(self._truth),
            root_causes=list(self._truth.values()),
            failure_domain="multiple_faults"
            if len(fault_types) > 1
            else self._domains.get(next(iter(fault_types), ""), ""),
        )
        self.session.write_gt(gt.model_dump(mode="json", exclude_none=True))

    def _record(
        self, status: str, action: ScheduledAction | None = None, **data: Any
    ) -> None:
        with self._journal_lock:
            record, line = journal_event(
                self.session_id,
                status,
                action,
                self.plan.events[action.event_index].summary
                if action is not None
                else None,
                datetime.now(UTC).isoformat(),
                time.monotonic() - self.t0 if self.t0 else None,
                data,
            )
            with (self.directory / "schedule-events.jsonl").open(
                "a", encoding="utf-8"
            ) as handle:
                handle.write(line)
            write_json_atomic(
                self.directory / "schedule-status.json",
                {
                    "completed": self.complete.is_set(),
                    "cancelled": self.cancelled.is_set() and not self.complete.is_set(),
                    "error": str(self._error) if self._error is not None else None,
                },
            )
            log_event(
                "schedule_event",
                f"Schedule {status}: session={self.session_id}, {record.get('summary', '')}"
                + (
                    f"; at={action.at:g}s; occurrence={action.occurrence_index + 1}; operation={record['operation']}"
                    if action
                    else ""
                ),
                **json_safe(record),
            )

    def _notify(self) -> None:
        with self._changed:
            self._revision += 1
            self._changed.notify_all()

    def start(self) -> None:
        with self._close_lock:
            self._start()

    def _start(self) -> None:
        if self._closed or self._thread is not None or self.cancelled.is_set():
            raise ValueError("This schedule has already started or closed")
        claim_runner(self.session_id, self)
        try:
            self.t0 = time.monotonic()
            self._record("started", t0_monotonic=self.t0)
            self._thread = threading.Thread(
                target=self._dispatch, name=f"schedule-{self.session_id}", daemon=True
            )
            self._thread.start()
        except BaseException:
            self._thread = None
            release_runner(self.session_id, self)
            raise

    def status(self) -> dict[str, Any]:
        return {
            "completed": self.complete.is_set(),
            "cancelled": self.cancelled.is_set() and not self.complete.is_set(),
            "error": str(self._error) if self._error is not None else None,
            "revision": self.observation_revision(),
        }

    def recheck_artifact(self) -> dict[str, Any]:
        """Read the fault occurrences that the timeline currently requires."""
        from nika.execution.presence import fault_label, recheck_artifact_with_retry

        with ExitStack() as stack:
            for scope in sorted(self._locks):
                stack.enter_context(self._locks[scope])
            self.raise_if_failed()
            checks = []
            for key, prepared in self._prepared.items():
                if key not in self._active:
                    continue
                raw = recheck_artifact_with_retry(prepared.failure, prepared.params)
                if not isinstance(raw, dict):
                    raise TypeError("recheck_artifact did not return a dict")
                checks.append(
                    {
                        **raw,
                        "fault": fault_label(prepared.failure),
                        "event_index": key[0],
                        "occurrence_index": key[1],
                    }
                )
            absent = any(
                not check.get("present")
                and check.get("error") in (None, "", "fault artifact absent")
                for check in checks
            )
            errors = [str(check["error"]) for check in checks if check.get("error")]
            return {
                "present": bool(checks)
                and all(check.get("present") for check in checks),
                "not_applicable": not checks,
                "fault": ",".join(dict.fromkeys(check["fault"] for check in checks)),
                "evidence": {"scheduled": True, "active_occurrences": checks},
                "error": "fault artifact absent"
                if absent
                else "; ".join(errors) or None,
            }

    def _dispatch(self) -> None:
        bind_session_dir(self.directory)
        actions = self.plan.actions()
        self._pool = ThreadPoolExecutor(max_workers=max(2, min(32, len(actions))))
        futures = []
        tails = {}
        try:
            for action in actions:
                if action.at > (self.plan.agent_start or 0):
                    self._agent_dispatch_ready.set()
                if self.cancelled.wait(
                    max(0.0, self.t0 + action.at - time.monotonic())
                ):
                    break
                self._record("dispatched", action)
                self._dispatched.add(action)
                key = (action.event_index, action.occurrence_index)
                scopes = self._scopes.get(key, {f"traffic/{action.event_index}"})
                if key in self._prepared:
                    # Failure injection aligns saved configs across the whole lab.
                    scopes = scopes | {"saved-config-artifacts"}
                dependencies = list({tails[s] for s in scopes if s in tails})
                future = self._pool.submit(self._execute, action, dependencies)
                for scope in scopes:
                    tails[scope] = future
                futures.append(future)
                if action.at == 0:
                    self._initial_futures.append(future)
            self._agent_dispatch_ready.set()
            for future in futures:
                future.result()
            if not self.cancelled.is_set():
                self.complete.set()
                self._record("completed")
        except BaseException as exc:  # noqa: BLE001 - record background runner failure
            self._fail(exc)
        finally:
            self._agent_dispatch_ready.set()
            self._pool.shutdown(wait=True, cancel_futures=True)
            self._notify()

    def _fail(self, error: BaseException) -> None:
        try:
            with self._journal_lock:
                if self._error is None:
                    self._error = error
                    self._record("failed", error=str(error))
        finally:
            self.cancelled.set()
            self._notify()

    def _execute(self, action: ScheduledAction, dependencies: list[Any]) -> None:
        bind_session_dir(self.directory)
        key = (action.event_index, action.occurrence_index)
        event = self.plan.events[action.event_index]
        try:
            for dependency in dependencies:
                dependency.result()
            with ExitStack() as stack:
                for scope in sorted(self._scopes.get(key, ())):
                    stack.enter_context(self._locks[scope])
                if self.cancelled.is_set():
                    self._record("cancelled", action)
                    return
                self._record("executing", action)
                if action.stopping:
                    result = self._stop(key)
                    self._record("recovered", action, verification=result)
                elif event.failure:
                    previous = (action.event_index, action.occurrence_index - 1)
                    if (
                        event.repeat
                        and action.occurrence_index > 0
                        and event.duration is not None
                        and event.duration < event.repeat.every
                        and self._recovered_at.get(previous, float("inf"))
                        > self.t0 + action.at
                    ):
                        raise ScheduleError(
                            "Previous recovery missed the next occurrence"
                        )
                    if (
                        event.duration is not None
                        and time.monotonic() >= self.t0 + action.at + event.duration
                    ):
                        raise ScheduleError(
                            "Failure activation missed its entire scheduled window"
                        )
                    prepared = self._prepared[key]
                    if not self.restored:
                        from nika.service.pingmesh.baseline import (
                            freeze_session_latency_baseline,
                        )

                        freeze_session_latency_baseline(vars(self.session))
                        self._active[key] = None
                        self.session.store.update_failure_injection(
                            self.session_id,
                            self._failure_ids[key],
                            {"start_time": time.time()},
                        )
                        prepared.inject()
                        prepared.refresh_record()
                    self._record(
                        "restored" if self.restored else "applied",
                        action,
                        resolved_params=prepared.resolved_params(),
                    )
                    if (
                        event.duration is not None
                        and time.monotonic() >= self.t0 + action.at + event.duration
                    ):
                        raise ScheduleError(
                            "Failure mutation completed after its scheduled window"
                        )
                    if self.restored:
                        check = prepared.failure.recheck_artifact(prepared.params)
                        verification = {
                            "verified": bool(check.get("present")),
                            "artifact": check,
                        }
                    else:
                        verification = prepared.verify()
                    if not verification.get("verified"):
                        raise ScheduleError(
                            f"Scheduled injection verification failed: {verification}"
                        )
                    prepared.failure.net_env.align_saved_configs()
                    if (
                        event.duration is not None
                        and time.monotonic() >= self.t0 + action.at + event.duration
                    ):
                        raise ScheduleError(
                            "Injection verification exceeded its fixed recovery boundary"
                        )
                    truth = prepared.failure.get_ground_truth()
                    if event.root_causes is not None:
                        assert_root_causes_match(truth, event.root_causes)
                    with self._journal_lock:
                        for cause in truth.root_causes:
                            self._truth[cause.pair_key()] = cause
                        self._write_truth()
                        self.session.store.update_failure_injection(
                            self.session_id,
                            self._failure_ids[key],
                            {
                                "status": "injected",
                                "verify_result": verification,
                                **(
                                    {}
                                    if self.restored
                                    else {"injection_params": prepared.recorded}
                                ),
                            },
                        )
                    self._record(
                        "verified",
                        action,
                        verification=verification,
                        root_causes=truth.model_dump(mode="json")["root_causes"],
                    )
                elif isinstance(event.traffic, str):
                    workload, details = self._workloads[event.traffic]
                    if event.traffic == "background":
                        # A failed launch may already have started some programs.
                        self._background_started = True
                    self.net_env.start_traffic_programs(workload)
                    self._record("applied", action, **details)
                elif isinstance(event.traffic, Burst):
                    self._active[key] = None
                    if event.duration is None:
                        raise ScheduleError("Burst traffic requires a duration")
                    self._bursts[key].start(
                        rate=event.traffic.rate,
                        packet_size=event.traffic.packet_size,
                        stop_at=self.t0 + action.at + event.duration,
                    )
                    self._record(
                        "applied",
                        action,
                        flows=[vars(flow) for flow in self._bursts[key].flows],
                        destination_ip=self._bursts[key].destination_ip,
                    )
                self._record("finished", action)
            self._notify()
        except BaseException as exc:
            try:
                if key in self._failure_ids:
                    with self._journal_lock:
                        self.session.store.update_failure_injection(
                            self.session_id,
                            self._failure_ids[key],
                            {
                                "status": "recover_failed"
                                if action.stopping
                                else "inject_failed",
                                "error": str(exc),
                            },
                        )
                self._record("operation_failed", action, error=str(exc))
            finally:
                self._fail(exc)
            raise

    def _stop(self, key: tuple[int, int]) -> dict[str, Any]:
        if key not in self._active:
            raise ScheduleError("Recovery ran before successful activation")
        if key in self._prepared:
            result = self._prepared[key].recover()
            self._prepared[key].failure.net_env.align_saved_configs()
        else:
            self._bursts[key].stop()
            result = {"verified": True}
        self._active.pop(key)
        self._recovered_at[key] = time.monotonic()
        if key in self._failure_ids:
            with self._journal_lock:
                self.session.store.update_failure_injection(
                    self.session_id,
                    self._failure_ids[key],
                    {
                        "status": "recovered",
                        "end_time": time.time(),
                        "recovery_result": result,
                    },
                )
        return result

    def raise_if_failed(self) -> None:
        if self._error is not None:
            raise ScheduleError(str(self._error)) from self._error
        if self.cancelled.is_set():
            raise ScheduleError("Session schedule was cancelled")

    def wait_agent_start(self) -> None:
        if self.cancelled.wait(
            max(0.0, self.t0 + (self.plan.agent_start or 0) - time.monotonic())
        ):
            self.raise_if_failed()
        self.raise_if_failed()
        self._agent_dispatch_ready.wait()
        self.raise_if_failed()
        if self.plan.agent_start is None:
            for future in self._initial_futures:
                try:
                    future.result()
                except Exception:
                    self.raise_if_failed()
                    raise
            if self.plan.static:
                if self._thread is None:
                    raise ScheduleError("Session scheduler has not started")
                self._thread.join()
            self.raise_if_failed()
        if self._initial_failure is not None:
            from nika.execution.presence import bind_injected_failure

            initial = self._initial_failure
            bind_injected_failure(self.session_id, initial.failure, initial.params)
            if not self.restored:
                from nika.execution.presence import (
                    fault_label,
                    record_injection_verify,
                )

                rows = self.session.store.get_session(self.session_id)[
                    "failure_injections"
                ]
                checks = [rows[i]["verify_result"] for i in self._failure_ids.values()]
                record_injection_verify(
                    fault=fault_label(initial.failure),
                    verify_result=checks[0]
                    if len(checks) == 1
                    else {
                        "verified": True,
                        "details": {"sub_results": checks},
                    },
                )
                validate_failure_effect(
                    self.session,
                    initial.failure,
                    list(self._failure_ids.values()),
                    self._initial_names(),
                )
        self._record("agent_released", planned_offset=self.plan.agent_start)

    def observation_revision(self) -> int:
        with self._changed:
            return self._revision

    def wait_for_progress(self, revision: int, timeout: float | None = None) -> None:
        with self._changed:
            self._changed.wait_for(
                lambda: (
                    self._revision != revision
                    or self.complete.is_set()
                    or self.cancelled.is_set()
                ),
                timeout,
            )
        self.raise_if_failed()

    @property
    def recovery_complete(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Stop dispatch, join owned work, and restore recoverable mutations."""
        with self._close_lock:
            if self._closed:
                return
            recovery_complete = self._close()
            if recovery_complete:
                self._closed = True

    def _close(self) -> bool:
        journal_errors: list[str] = []
        recovery_errors: list[str] = []
        try:
            self.cancelled.set()
            self._notify()
            if self._thread:
                self._thread.join()
            for action in self.plan.actions():
                if (
                    action not in self._dispatched
                    and action not in self._cancelled_logged
                ):
                    try:
                        self._record("cancelled", action, reason="session closing")
                        self._cancelled_logged.add(action)
                    except Exception as exc:  # noqa: BLE001 - journal errors must not skip recovery
                        journal_errors.append(str(exc))
            for key in reversed(list(self._active)):
                prepared = self._prepared.get(key)
                if prepared is not None and not callable(
                    getattr(prepared.failure, "recover_fault", None)
                ):
                    continue
                try:
                    self._stop(key)
                except Exception as exc:  # noqa: BLE001 - collect cleanup errors
                    if key not in self._active:
                        journal_errors.append(str(exc))
                        continue
                    recovery_errors.append(str(exc))
                    # Preserve snapshots that depend on the failed recovery step.
                    break
            for key, burst in list(self._bursts.items()):
                try:
                    burst.stop()
                    self._bursts.pop(key, None)
                except Exception as exc:  # noqa: BLE001 - collect cleanup errors
                    recovery_errors.append(str(exc))
            if self._background_started:
                from nika.traffic.profiles import stop_background_traffic

                try:
                    stop_background_traffic(self.net_env)
                    self._background_started = False
                except Exception as exc:  # noqa: BLE001 - collect cleanup errors
                    recovery_errors.append(str(exc))
        finally:
            try:
                release_runner(
                    self.session_id,
                    self,
                    owner_path=self.directory / "schedule-owner.json",
                )
            except OSError as exc:
                journal_errors.append(str(exc))
        errors = [*recovery_errors, *journal_errors]
        failed = self._error
        if errors and self._error is None:
            self._error = ScheduleError(f"Schedule cleanup failed: {errors}")
        try:
            self._record("closed", cleanup_errors=errors)
        except Exception as exc:  # noqa: BLE001 - preserve recovery state on journal failure
            errors.append(str(exc))
            if self._error is None:
                self._error = ScheduleError(f"Schedule cleanup failed: {errors}")
        if not recovery_errors:
            self._closed = True
        if errors:
            # A fault that failed to inject often cannot be recovered either.
            cause = f" after the schedule failed: {failed}" if failed else ""
            raise ScheduleError(f"Schedule cleanup failed: {errors}{cause}")
        return True


def continuation_prompt(description: str, report: str) -> str:
    return (
        description
        + "\n\nObservation is continuing. Inspect the network again and update your diagnosis."
        + "\nRetain findings from earlier observations, including faults that have recovered."
        + "\nYour previous provisional report follows:\n"
        + report
    )
