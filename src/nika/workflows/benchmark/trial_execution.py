"""Execute a single trial, from network setup to its final outcome and grade."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from nika.benchmark_engine import (
    benchmark_engine,
    engine_checks_fault_presence,
)
from nika.benchmark_engine.tasks import ResolvedTask
from nika.config import resolve_results_root
from nika.engine_protocol import (
    AgentAccess,
    EngineError,
    LifecycleProtocol,
    Scores,
    TrialHandle,
    TrialRequest,
    TrialStopStatus,
)
from nika.firecracker import firecracker_enabled
from nika.firecracker.case import wants_case_image
from nika.firecracker.schedule import trial_variant
from nika.firecracker.trial import (
    TrialLab,
    active_trial_lab,
)
from nika.net_env.deploy_options import DEPLOY_KEYS
from nika.net_env.net_env_pool import (
    resolve_scenario_id,
    resolve_scenario_topo_size,
    scenario_requires_topo_size,
)
from nika.utils.lifecycle import (
    LifecycleTrace,
    run_id_of,
)
from nika.utils.session import Session
from nika.utils.session_artifacts import RUN_FILENAME, read_json_record
from nika.utils.session_resolve import TrialAbsent
from nika.utils.session_store import SessionStore, launcher_nonce
from nika.workflows.agent.run import start_agent
from nika.workflows.benchmark.attempt import TrialChanged, generation, verify_claim
from nika.workflows.benchmark.display import (
    BenchmarkProgress,
    quiet_third_party_logging,
    vprint,
)
from nika.workflows.benchmark.engine_lifecycle import stop_recorded_trial
from nika.workflows.benchmark.outcomes import (
    RETRYABLE_OUTCOMES,
    classify_trial_failure,
)
from nika.workflows.benchmark.run_settings import (
    release_fields_for_session,
)
from nika.workflows.benchmark.trial_finalize import publish_and_grade
from nika.workflows.benchmark.trial_record import (
    TrialRecord,
    engine_record,
    mark_session_aborted,
    patch_trial_record,
    record_failed_start,
    stop_trial,
)
from nika.workflows.benchmark.trial_record import (
    ensure_messages_file as _ensure_messages_file,
)
from nika.workflows.benchmark.trial_record import (
    set_trial_outcome as _set_trial_outcome,
)
from nika.workflows.benchmark.trials import (
    Trial,
    has_valid_submission,
    store_session_id_for_trial,
    trial_dir,
)
from nika.workflows.eval.session import score_trial

if TYPE_CHECKING:
    from nika.benchmark_engine.schedule import EngineSessionScheduler

# ``release_meta`` key of the release's access policy; not written to run.json.
RELEASE_ACCESS_KEY = "agent_access"


_BENCHMARK_DONE_PREFIX = "benchmark_done "

_OPTION_LABELS = {
    "topo": "Topo",
    "igp": "IGP",
    "bgp_mode": "BGP",
    "rpki": "RPKI",
    "backend": "Backend",
    "device_profile": "Device",
}


def _release_access(release_meta: dict | None) -> AgentAccess | None:
    """The access policy a release run's trials pass to the engine's gateway."""
    raw = (release_meta or {}).get(RELEASE_ACCESS_KEY)
    return AgentAccess.model_validate(raw) if raw else None


def _require_submission(session_dir: Path) -> None:
    """Treat an agent return without a submission as an agent failure."""
    if not has_valid_submission(session_dir):
        raise RuntimeError(
            "Agent completed without writing required submission: "
            f"{session_dir / 'submission.json'}"
        )


def _trial_handle(
    session_id: str, session_dir: Path, *, agent_session_id: str | None = None
) -> TrialHandle:
    return TrialHandle(
        session_id=session_id,
        trial_dir=str(session_dir),
        agent_session_id=agent_session_id,
    )


def _close_quietly(
    session_id: str,
    session_dir: Path,
    *,
    trace: LifecycleTrace,
    status: TrialStopStatus = "finished",
    handle: TrialHandle | None = None,
    created_at: str | None = None,
    expected_session_id: str | None = None,
) -> None:
    active_handle = handle or _trial_handle(session_id, session_dir)
    # Only explicit absence confirms teardown without a successful stop.
    with trace.stage("teardown"):
        try:
            if not (
                firecracker_enabled()
                and active_trial_lab() is None
                and stop_recorded_trial(
                    session_id,
                    session_dir,
                    status=status,
                    agent_session_id=active_handle.agent_session_id,
                    created_at=created_at,
                )
            ):
                stop_trial(
                    benchmark_engine(),
                    active_handle,
                    status=status,
                    created_at=created_at,
                    expected_session_id=expected_session_id,
                )
        except TrialAbsent:
            pass  # Already closed (worker cleanup) or never registered.


@contextmanager
def _unchanged_trial(
    session_id: str, session_dir: Path, expected: dict | None
) -> Iterator[SessionStore]:
    """Guard failure bookkeeping after the engine has released the lab."""
    session = Session()
    with session.store.mutation_lock():
        if (
            not expected
            or read_json_record(session_dir / RUN_FILENAME) != expected
            or session.store.is_running(session_id)
        ):
            raise TrialChanged(f"Session {session_id} changed during grading")
        yield session.store


def _finish_batch_trial(
    *,
    session_id: str,
    session_dir: Path,
    result_dir: str | None,
    trace: LifecycleTrace,
    error: BaseException | None = None,
    handle: TrialHandle | None = None,
    created_at: str | None = None,
    expected_session_id: str | None = None,
) -> str:
    """Commit a ready trial's outcome before grading, even after a worker exit.

    A normal return means the caller already verified the submission and
    stopped the lab. After an error, classify before teardown and check again
    for a submission written while the worker was stopping.
    """
    active_handle = handle or _trial_handle(session_id, session_dir)
    owner_sid = (
        active_handle.session_id if expected_session_id is None else expected_session_id
    )
    outcome = "success"
    if error is not None:
        if not has_valid_submission(session_dir):
            outcome = classify_trial_failure(error, session_dir=session_dir)
        _close_quietly(
            session_id,
            session_dir,
            status="error" if outcome in RETRYABLE_OUTCOMES else "finished",
            trace=trace,
            handle=active_handle,
            created_at=created_at,
            expected_session_id=owner_sid,
        )

    def grade(
        handle: TrialHandle,
        *,
        result_dir: str | None,
        expected_record: dict | None,
        infra_evidence: bool,
    ) -> Scores:
        return score_trial(
            benchmark_engine(),
            handle,
            result_dir=result_dir,
            expected_record=expected_record,
            infra_evidence=infra_evidence,
        )

    return publish_and_grade(
        session_id=session_id,
        session_dir=session_dir,
        result_dir=result_dir,
        trace=trace,
        error=error,
        active_handle=active_handle,
        created_at=created_at,
        owner_sid=owner_sid,
        outcome=outcome,
        guard=_unchanged_trial,
        ensure_messages=_ensure_messages_file,
        grade=grade,
    )


def finalize_timed_out_trial(
    trial: Trial,
    *,
    result_dir: str | None,
    error: BaseException,
    trace: LifecycleTrace | None = None,
    expected_claim: dict | None = None,
) -> None:
    """Finalize a stopped worker's trial if task setup completed."""
    if trace is None:
        trace = trial_trace(trial, result_dir=result_dir, release_meta=None)
    results_root = resolve_results_root(result_dir)
    session_dir = trial_dir(results_root, trial.case_key, trial.trial_index)
    session_id = (
        store_session_id_for_trial(trial.trial_id, result_dir) or trial.trial_id
    )

    run_meta = (
        verify_claim(session_dir, expected_claim)
        if expected_claim
        else read_json_record(session_dir / RUN_FILENAME)
    )
    if expected_claim is None and run_meta and run_meta.get("agent_session_id"):
        raise TrialChanged("Missing worker identity")
    handle = _trial_handle(
        session_id,
        session_dir,
        agent_session_id=(run_meta or {}).get("agent_session_id"),
    )
    created_at = (run_meta or {}).get("created_at")
    expected_session_id = (run_meta or {}).get("session_id") or session_id
    if not (run_meta and run_meta.get("ready") is True):
        # Killed before ``begin`` returned: nothing to score, but undeploy the
        # lab so it cannot overlap the next (possibly exclusive) trial.
        _close_quietly(
            session_id,
            session_dir,
            status="error",
            trace=trace,
            handle=handle,
            created_at=created_at,
            expected_session_id=expected_session_id,
        )
        return
    outcome = _finish_batch_trial(
        session_id=session_id,
        session_dir=session_dir,
        result_dir=result_dir,
        error=error,
        trace=trace,
        handle=handle,
        created_at=created_at,
        expected_session_id=expected_session_id,
    )
    print(f"[{trial.trial_id}] finalized killed trial as {outcome} under {session_dir}")


def run_single_case(
    row: dict[str, Any],
    agent_type: str,
    llm_provider: str | None,
    model: str | None,
    max_steps: int | None,
    *,
    result_dir: str | None = None,
    session_tag: str | None = None,
    release_meta: dict | None = None,
    trial_id: str | None = None,
    trial_index: int | None = None,
    case_key: str | None = None,
    verbose: bool = False,
    progress: BenchmarkProgress | None = None,
    trace: LifecycleTrace | None = None,
) -> tuple[str, Path]:
    """Run one benchmark case (env → inject → agent → close + metrics).

    LLM judge and CSV summary are offline via ``nika eval judge`` /
    ``nika eval summary``.

    Returns:
        The session id and session directory for the completed run.
    """

    release = (release_meta or {}).get("version")
    resolved = ResolvedTask.from_row(row)
    failure = row["failure"]
    scenario = row["scenario"]
    topo_size = resolved.task["topo_size"]
    telemetry = resolved.task.get("telemetry")
    deploy_bits = [
        f"{_OPTION_LABELS[key]}: {'on' if key == 'rpki' else row[key]}"
        for key in DEPLOY_KEYS
        if row.get(key)
    ]
    if telemetry:
        deploy_bits.append(f"Telemetry: {', '.join(telemetry)}")
    if row.get("traffic"):
        deploy_bits.append(f"Traffic: {row['traffic']['pattern']}")
    # Batch trials stay quiet unless -v; bare single-case CLI keeps the banner.
    if verbose or not trial_id:
        print(
            f"Running benchmark for Failure: {failure}, Scenario: {scenario}, "
            f"Topo Size: {topo_size}"
            + (f", {', '.join(deploy_bits)}" if deploy_bits else "")
            + (f", Trial: {trial_id}" if trial_id else ""),
            flush=True,
        )

    if not verbose:
        quiet_third_party_logging()

    size = (
        resolve_scenario_topo_size(scenario, topo_size)
        if scenario_requires_topo_size(scenario)
        else None
    )
    return _run_engine_trial(
        {**resolved.model_dump(), "release": release},
        facts=dict(
            scenario_name=resolve_scenario_id(scenario),
            scenario_topo_size=size,
            problem_names=resolved.failures,
        ),
        scheduled=row.get("schedule") is not None,
        summary=f"scenario={scenario} failure={failure}",
        agent_type=agent_type,
        llm_provider=llm_provider,
        model=model,
        max_steps=max_steps,
        result_dir=result_dir,
        session_tag=session_tag,
        release_meta=release_meta,
        trial_id=trial_id,
        trial_index=trial_index,
        case_key=case_key,
        candidate_option_id=row.get("candidate_option_id"),
        verbose=verbose,
        progress=progress,
        trace=trace,
    )


def _start_trial(
    engine: LifecycleProtocol,
    request: TrialRequest,
    facts: dict[str, Any],
    trace: LifecycleTrace,
) -> TrialHandle:
    with trace.stage("setup"):
        try:
            token = launcher_nonce.set(generation.get())
            try:
                handle = engine.start_trial(request)
            finally:
                launcher_nonce.reset(token)
        except FileExistsError as exc:
            # Registration precedes the owner's first run.json write.
            raise TrialChanged(f"Session {request.session_id} already exists") from exc
        except Exception:
            if request.trial_dir and request.session_id:
                record_failed_start(
                    _trial_handle(request.session_id, Path(request.trial_dir)), facts
                )
            raise
        trace.attach(handle.trial_path)
    return handle


def _claim_trial(
    engine: LifecycleProtocol,
    handle: TrialHandle,
    release: str | None,
    facts: dict[str, Any],
) -> TrialRecord:
    try:
        return TrialRecord.create(
            handle, engine=engine_record(engine, handle, release), facts=facts
        )
    except BaseException as exc:
        # Stop our lab without stamping a record we could not claim.
        try:
            engine.stop_trial(handle, status="error")
        except Exception as cleanup_error:  # noqa: BLE001 - preserve original error
            exc.add_note(f"Trial cleanup failed: {cleanup_error}")
        raise


@dataclass
class _ActiveTrial:
    """The claimed attempt and resources still owned by the frontend."""

    engine: LifecycleProtocol
    handle: TrialHandle
    record: TrialRecord
    trace: LifecycleTrace
    trial_id: str | None
    progress: BenchmarkProgress | None
    created_at: str | None = None
    ready: bool = False
    scheduler: EngineSessionScheduler | None = None

    def phase(self, name: str) -> None:
        if self.progress is not None and self.trial_id:
            self.progress.set_phase(self.trial_id, name)

    def prepare(
        self,
        *,
        scheduled: bool,
        release_meta: dict | None,
        candidate_option_id: str | None,
        trial_index: int | None,
        case_key: str | None,
    ) -> str:
        self.phase("prepare")
        with self.trace.stage("prepare"):
            task = self.engine.begin(self.handle)
            if scheduled and not task.scheduled:
                raise EngineError(
                    "This benchmark engine does not support scheduled tasks"
                )
            if task.scheduled:
                from nika.benchmark_engine.schedule import EngineSessionScheduler

                self.scheduler = EngineSessionScheduler(self.engine, self.handle)
                self.scheduler.prepare()
        # Publish readiness and trial identity in one session snapshot so
        # watchdogs cannot see a ready task with only part of its metadata.
        fields = release_fields_for_session(release_meta) if release_meta else {}
        if candidate_option_id:
            fields["candidate_option_id"] = candidate_option_id
        if self.trial_id:
            fields.update(
                trial_id=self.trial_id, trial_index=trial_index, case_key=case_key
            )
        self.record.update_session(
            task_description=task.task_description, ready=True, **fields
        )
        self.ready = True
        return task.task_description

    def run_agent(
        self,
        description: str,
        *,
        agent_type: str,
        llm_provider: str | None,
        model: str | None,
        max_steps: int | None,
        release: str | None,
        release_meta: dict | None,
    ) -> None:
        self.phase("agent")

        def release_scheduled_agent() -> None:
            if self.scheduler is None:
                raise EngineError("Trial scheduler is no longer available")
            self.scheduler.start()
            self.scheduler.wait_agent_start()

        self.trace.start("agent")
        try:
            start_agent(
                agent_type=agent_type,
                llm_provider=llm_provider,
                model=model,
                max_steps=max_steps,
                session_id=self.handle.session_id,
                task_description=description,
                trial_record=self.record,
                trial_handle=self.handle,
                # Bare single-case CLI streams agent output like session-mode
                # ``nika agent run``; batch trials stay quiet.
                stream_output=not self.trial_id,
                # The frontend samples presence when the engine delegates that check.
                check_fault_presence=not engine_checks_fault_presence(
                    self.engine, release
                ),
                access=_release_access(release_meta),
                diagnosis_ready=release_scheduled_agent
                if self.scheduler is not None
                else None,
            )
            if self.scheduler is not None:
                self.scheduler.raise_if_failed()
        except BaseException as error:
            self.trace.end("agent", error)
            raise
        finally:
            if self.scheduler is not None:
                owned_scheduler, self.scheduler = self.scheduler, None
                owned_scheduler.close()
        self.trace.end("agent")
        _require_submission(self.handle.trial_path)

    def teardown(self) -> None:
        self.phase("eval")
        with self.trace.stage("teardown"):
            try:
                stop_trial(self.engine, self.handle, created_at=self.created_at)
            except TrialAbsent:
                pass

    def abort(self) -> None:
        handle = self.handle
        session_id, session_dir = handle.session_id, handle.trial_path
        try:
            with self.trace.stage("teardown"):
                stop_trial(
                    self.engine, handle, status="aborted", created_at=self.created_at
                )
            mark_session_aborted(
                session_dir,
                session_id=session_id,
                agent_session_id=handle.agent_session_id,
                created_at=self.created_at,
            )
            print(f"cleaned up interrupted session {session_id} (lab undeployed)")
        except Exception as cleanup_error:  # noqa: BLE001 - best effort
            print(
                f"WARNING: could not clean up interrupted session "
                f"{session_id}: {cleanup_error}"
            )

    def fail(self, verbose: bool) -> None:
        handle = self.handle
        session_id, session_dir = handle.session_id, handle.trial_path
        _close_quietly(
            session_id,
            session_dir,
            status="error",
            trace=self.trace,
            handle=handle,
            created_at=self.created_at,
        )
        vprint(verbose, f"cleaned up failed session {session_id} (lab undeployed)")

        def _mark_error(run_meta: dict[str, Any]) -> None:
            run_meta["status"] = "error"
            if not run_meta.get("outcome"):
                run_meta["outcome"] = "error"

        try:
            patch_trial_record(
                session_dir,
                _mark_error,
                session_id=session_id,
                agent_session_id=handle.agent_session_id,
                created_at=self.created_at,
            )
        except (OSError, TrialChanged):
            pass

    def finish_batch(
        self, result_dir: str | None, error: BaseException | None = None
    ) -> str:
        return _finish_batch_trial(
            session_id=self.handle.session_id,
            session_dir=self.handle.trial_path,
            result_dir=result_dir,
            trace=self.trace,
            handle=self.handle,
            created_at=self.created_at,
            error=error,
        )

    def recover(
        self, error: BaseException, result_dir: str | None, verbose: bool
    ) -> str | None:
        """Only a ready batch trial can turn an execution error into an outcome."""
        if self.scheduler is not None:
            try:
                self.scheduler.close()
            except Exception as cleanup_error:  # noqa: BLE001 - preserve original error
                error.add_note(f"Schedule cleanup failed: {cleanup_error}")
        self.trace.end_all(error)
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            self.abort()
        elif self.trial_id and self.ready:
            return self.finish_batch(result_dir, error)
        else:
            self.fail(verbose)
        return None

    def grade_direct(self, result_dir: str | None) -> None:
        handle = self.handle
        session_id, session_dir = handle.session_id, handle.trial_path
        expected = verify_claim(
            session_dir,
            {
                "session_id": session_id,
                "agent_session_id": handle.agent_session_id,
                "created_at": self.created_at,
            },
        )
        with _unchanged_trial(session_id, session_dir, expected):
            _ensure_messages_file(session_dir)
        try:
            with self.trace.stage("grade"):
                score_trial(
                    self.engine,
                    handle,
                    result_dir=result_dir,
                    complete=True,
                    expected_record=expected,
                )
        except TrialChanged:
            raise
        except BaseException as exc:
            with _unchanged_trial(session_id, session_dir, expected):
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    mark_session_aborted(
                        session_dir,
                        session_id=session_id,
                        agent_session_id=handle.agent_session_id,
                        created_at=self.created_at,
                        locked=True,
                    )
                else:
                    _set_trial_outcome(
                        session_dir,
                        outcome="error",
                        status="error",
                        session_id=session_id,
                        agent_session_id=handle.agent_session_id,
                        created_at=self.created_at,
                        locked=True,
                    )
            raise


def _run_engine_trial(
    task_fields: dict[str, Any],
    *,
    facts: dict[str, Any],
    scheduled: bool,
    summary: str,
    agent_type: str,
    llm_provider: str | None,
    model: str | None,
    max_steps: int | None,
    result_dir: str | None,
    session_tag: str | None,
    release_meta: dict | None,
    trial_id: str | None,
    trial_index: int | None,
    case_key: str | None,
    candidate_option_id: str | None = None,
    verbose: bool = False,
    progress: BenchmarkProgress | None = None,
    trace: LifecycleTrace | None = None,
) -> tuple[str, Path]:
    """Run one trial on the benchmark engine (env → inject → agent → score).

    *task_fields* name the task in the ``TrialRequest``. *scheduled* tells
    that the task row has a schedule, which the engine must support.
    *trace* records the lifecycle stages; a batch trial passes the one whose
    ``setup`` stage it already opened.
    """

    predetermined_dir = None
    if trial_id:
        if case_key is None or trial_index is None:
            if "__t" not in trial_id:
                raise ValueError(
                    f"Invalid trial_id {trial_id!r}; expected '{{case_key}}__tNN'."
                )
            key_part, index_part = trial_id.rsplit("__t", 1)
            case_key = case_key or key_part
            trial_index = trial_index or int(index_part)
        trial_index = int(trial_index)
        predetermined_dir = str(
            trial_dir(resolve_results_root(result_dir), case_key, trial_index)
        )

    engine = benchmark_engine()
    request = TrialRequest(
        **task_fields,
        # Trial directory stays ``trials/{trial_id}``; SessionStore key must also
        # incorporate result_dir so parallel same-task runs do not share a lab.
        session_id=store_session_id_for_trial(trial_id, result_dir) or trial_id,
        trial_dir=predetermined_dir,
        result_dir=result_dir,
        session_tag=session_tag,
    )

    if trace is None:
        trace = LifecycleTrace(
            trial_id=trial_id,
            run_id=run_id_of(release_meta),
            setup_mode="fresh",
            session_dir=predetermined_dir,
        )
    if progress is not None and trial_id:
        progress.set_phase(trial_id, "deploy")
    handle = _start_trial(engine, request, facts, trace)
    record = _claim_trial(engine, handle, request.release, facts)
    active = _ActiveTrial(engine, handle, record, trace, trial_id, progress)
    done = (
        f"{_BENCHMARK_DONE_PREFIX}session_id={handle.session_id} {summary} "
        f"session_dir={handle.trial_path}"
    )
    try:
        active.created_at = getattr(record, "created_at", None)
        description = active.prepare(
            scheduled=scheduled,
            release_meta=release_meta,
            candidate_option_id=candidate_option_id,
            trial_index=trial_index,
            case_key=case_key,
        )
        active.run_agent(
            description,
            agent_type=agent_type,
            llm_provider=llm_provider,
            model=model,
            max_steps=max_steps,
            release=request.release,
            release_meta=release_meta,
        )
        active.teardown()
    except BaseException as exc:
        outcome = active.recover(exc, result_dir, verbose)
        if outcome is None:
            raise
        vprint(verbose, f"{done} outcome={outcome}")
        if outcome in RETRYABLE_OUTCOMES:
            raise
    else:
        # Grading must never trigger a second stop on a reused ID.
        if trial_id:
            active.finish_batch(result_dir)
        else:
            active.grade_direct(result_dir)
        vprint(verbose or not trial_id, done)
    return handle.session_id, handle.trial_path


class WorkerOptions(TypedDict):
    """Inputs shared by working cases and release selectors."""

    agent_type: str
    llm_provider: str | None
    model: str | None
    max_steps: int | None
    result_dir: str | None
    session_tag: str | None
    release_meta: dict | None


class _TrialOptions(WorkerOptions):
    trial_id: str
    trial_index: int
    case_key: str
    verbose: bool
    progress: BenchmarkProgress | None
    trace: LifecycleTrace


def execute_trial(
    trial: Trial,
    *,
    agent_type: str,
    llm_provider: str | None,
    model: str | None,
    max_steps: int | None,
    result_dir: str | None,
    session_tag: str | None,
    release_meta: dict | None,
    verbose: bool = False,
    progress: BenchmarkProgress | None = None,
) -> None:
    # Runs in-process or as a spawn worker; silence before FastMCP re-import noise.
    quiet_third_party_logging()
    trace = trial_trace(trial, result_dir=result_dir, release_meta=release_meta)
    # Restoring a lab image (Firecracker) is part of the trial's setup.
    trace.start("setup")
    try:
        with _firecracker_trial_scope(
            trial, agent_type=agent_type, result_dir=result_dir
        ):
            options = _TrialOptions(
                agent_type=agent_type,
                llm_provider=llm_provider,
                model=model,
                max_steps=max_steps,
                result_dir=result_dir,
                session_tag=session_tag,
                release_meta=release_meta,
                trial_id=trial.trial_id,
                trial_index=trial.trial_index,
                case_key=trial.case_key,
                verbose=verbose,
                progress=progress,
                trace=trace,
            )
            task = trial.task
            if task is None:
                assert trial.row is not None
                run_single_case(row=trial.row, **options)
                return

            # Release tasks carry only a selector. The engine owns their inputs.
            meta = release_meta or {}
            if trial.engine_vm:
                from nika.benchmark_engine.client import EngineClient
                from nika.release.provenance import engine_api_version

                client = benchmark_engine()
                if isinstance(client, EngineClient):
                    # TrialLab opens a fresh image-only client for each VM.
                    client.api_version = engine_api_version(
                        meta["provenance"]["engine"]
                    )
                    client._api_release = str(meta["version"])
            failure = "+".join(task.faults)
            if verbose:
                print(
                    f"Running benchmark for Failure: {failure}, "
                    f"Scenario: {task.scenario}, Topo Size: {task.topo_size or ''}, "
                    f"Trial: {trial.trial_id}",
                    flush=True,
                )
            _run_engine_trial(
                {
                    "task_id": task.task_id,
                    "release": str(meta["version"]),
                    "split": str(meta["split"]),
                },
                facts=dict(
                    scenario_name=task.scenario,
                    scenario_topo_size=task.topo_size,
                    problem_names=task.faults,
                ),
                scheduled=False,
                summary=f"scenario={task.scenario} failure={failure}",
                **options,
            )
    except BaseException as error:
        trace.end_all(error)
        raise


def trial_trace(
    trial: Trial, *, result_dir: str | None, release_meta: dict | None
) -> LifecycleTrace:
    """Lifecycle trace written to the batch trial's directory."""
    return LifecycleTrace(
        trial_id=trial.trial_id,
        run_id=run_id_of(release_meta),
        setup_mode="restore" if firecracker_enabled() else "fresh",
        session_dir=trial_dir(
            resolve_results_root(result_dir), trial.case_key, trial.trial_index
        ),
    )


def _firecracker_trial_scope(trial: Trial, *, agent_type: str, result_dir: str | None):
    """Restore the trial's lab from a lab image with Firecracker execution."""
    if not firecracker_enabled():
        return nullcontext()
    from nika.agents.registry import get_agent_spec
    from nika.agents.sandbox.backend import backend_class
    from nika.agents.sandbox.config import resolve_sandbox_config
    from nika.firecracker.trial import gateway_route

    gateway_hosts = None
    if get_agent_spec(agent_type).template is not None:
        backend = backend_class(resolve_sandbox_config().backend)
        gateway_hosts = gateway_route(
            backend.gateway_agent_host, bind_host=backend.gateway_bind_host
        )

    return TrialLab(
        trial_variant(trial),
        generation=generation.get(),
        trial_key=store_session_id_for_trial(trial.trial_id, result_dir)
        or trial.trial_id,
        owner=str(resolve_results_root(result_dir)),
        gateway_hosts=gateway_hosts,
        case_row=trial.row
        if trial.row is not None and wants_case_image(trial.row)
        else None,
    )
