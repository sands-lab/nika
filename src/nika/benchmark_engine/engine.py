"""Benchmark engine: deploys, injects, serves tools to, and scores trials.

Releases whose manifest pins no ``engine`` run on it in process; a release's
engine container serves the same class. The wrapped workflows already forward
to NIKA Remote when it is enabled. Each trial's MCP gateway runs here too, so
everything the agent observes comes from the release.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from nika import engine_protocol
from nika.config import BENCHMARK_VERSION
from nika.engine_protocol import (
    AgentEndpoints,
    AgentTask,
    EngineDescription,
    EngineError,
    FaultCheck,
    GatewayRequest,
    Resource,
    ScheduleOperation,
    Scores,
    TaskList,
    TrialHandle,
    TrialRequest,
    TrialStopStatus,
)
from nika.execution.env_start import start_net_env
from nika.execution.grading import grade_trial
from nika.execution.presence import (
    PresenceWatch,
    anomaly_expected,
    bound_injected_failure,
    log_presence_check,
    presence_record,
    recheck_bound_artifact,
    remote_lab,
)
from nika.execution.session_close import close_session
from nika.execution.trial_lab import active_trial_lab
from nika.mcp.gateway.lifecycle import (
    SANDBOX_GATEWAY_AGENT_HOST,
    GatewayLeases,
    session_mcp_servers,
)
from nika.net_env.deploy_options import DEPLOY_KEYS
from nika.net_env.net_env_pool import scenario_requires_topo_size
from nika.remote.host_info import engine_host_info
from nika.utils.logger import bind_session_dir
from nika.utils.session import Session, frontend_trial_record
from nika.utils.session_resolve import load_session_meta_for_close
from nika.utils.session_store import SessionStore

if TYPE_CHECKING:
    from nika.benchmark_engine.tasks import ResolvedTask
    from nika.execution.schedule import SessionScheduler
    from nika.remote.schedule import RemoteSessionScheduler


class _TrafficOptions(TypedDict, total=False):
    defer_background_traffic: bool
    defer_business_traffic: bool


# Commit an engine image was built from (see ``docker/Dockerfile``).
ENV_ENGINE_COMMIT = "NIKA_ENGINE_COMMIT"

# Session-document keys that describe the network as built; ``start_trial``
# reports them in ``TrialHandle.environment``. ``validation_<verifier>`` file
# names are added separately, except the fault check's.
_ENVIRONMENT_KEYS = (
    "lab_name",
    "backend",
    "scenario_params",
    "topology_file",
    "runtime_workdir",
    "resource_metrics",
    "metadata",
)
_FAULT_VALIDATION_KEY = "validation_failure_effect"


def deployed_environment(session_meta: dict) -> dict:
    """The deployed network of a trial, from its session document."""
    environment = {
        key: session_meta[key]
        for key in _ENVIRONMENT_KEYS
        if session_meta.get(key) is not None
    }
    environment.update(
        (key, value)
        for key, value in session_meta.items()
        if key.startswith("validation_")
        and key != _FAULT_VALIDATION_KEY
        and value is not None
    )
    return environment


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class BenchmarkEngine:
    """Runs this NIKA's environments, failures, MCP gateway, and scoring."""

    def __init__(self) -> None:
        self._guards: dict[str, threading.RLock] = defaultdict(threading.RLock)
        self._owners: dict[str, str | None] = {}
        self._closing: set[str] = set()
        self._gateways = GatewayLeases()
        self._pending_recovery: dict[
            tuple[str, str | None], SessionScheduler | RemoteSessionScheduler
        ] = {}
        self._schedulers: dict[str, SessionScheduler | RemoteSessionScheduler] = {}
        # Fault-presence reads after the agent starts, by trial.
        self._presence: dict[str, PresenceWatch] = {}
        # Started trials: the task ``begin`` prepares, and whether the
        # environment came up with its failure already injected.
        self._started: dict[str, tuple[ResolvedTask, bool]] = {}

    def describe(self, release: str | None = None) -> EngineDescription:
        """Describe *release*; this engine serves every release NIKA ships."""
        from nika.release.catalog import load_engine_release, read_git_commit

        loaded = load_engine_release(
            release or BENCHMARK_VERSION, split=None, read_tasks=None
        )
        commit, dirty = read_git_commit()
        if commit is None:
            # An engine image: built from a clean commit, without ``.git``.
            commit = os.environ.get(ENV_ENGINE_COMMIT) or None
        return EngineDescription(
            api_versions=sorted(engine_protocol.SUPPORTED_API_VERSIONS),
            release_id=loaded.id,
            release_version=loaded.version,
            engine_commit=commit,
            engine_dirty=dirty,
            task_file_sha256={
                str(meta["cases_file"]): _sha256(loaded.root / meta["cases_file"])
                for meta in loaded.splits.values()
            },
            host=engine_host_info(),
            presence_checks=True,
            capabilities={
                "tool_call_limits": True,
                "opaque_agent_id": True,
                "presence_checks": True,
                "native_oracle": True,
                "scheduled_trials": True,
            },
        )

    def list_tasks(self, release: str, split: str) -> TaskList:
        """List *release*'s tasks in *split* once this NIKA can serve them all."""
        from nika.benchmark_engine.tasks import task_info
        from nika.release.catalog import (
            load_engine_release,
            verify_local_release_tasks,
        )

        loaded = load_engine_release(release, split=split)
        verify_local_release_tasks(loaded)
        return TaskList(
            release=loaded.version,
            split=loaded.split,
            task_file_sha256=_sha256(loaded.cases_path),
            tasks=[task_info(row) for row in loaded.cases],
        )

    def start_trial(self, request: TrialRequest) -> TrialHandle:
        from nika.benchmark_engine.tasks import resolve_trial
        from nika.task_identity import benchmark_row_fingerprint

        resolved = resolve_trial(request)
        task = resolved.task
        scenario = task["scenario"]
        size = (
            task.get("topo_size") or None
            if scenario_requires_topo_size(scenario)
            else None
        )
        from nika.schedule import schedule_for_task

        plan = schedule_for_task(task)
        image_lab = active_trial_lab()
        from nika.utils.session_store import capture_registration

        acquired = {}
        session_id: str | None = None
        trial_dir = request.trial_dir
        try:
            with frontend_trial_record(), capture_registration() as acquired:
                session_id = self._deploy(
                    request, task, scenario, size, plan, image_lab
                )
            session = Session().load_running_session(session_id=session_id)
            if acquired and session.resolve_agent_session_id() != acquired.get(
                "agent_session_id"
            ):
                raise FileExistsError("Deployment replaced")
            fingerprint = benchmark_row_fingerprint(task)
            if request.release:
                session.update_session(
                    benchmark_fingerprint=fingerprint, benchmark_version=request.release
                )
            else:
                session.update_session(benchmark_fingerprint=fingerprint)
            if trial_dir is None:
                trial_dir = str(load_session_meta_for_close(session_id)["session_dir"])
            agent_session_id = session.resolve_agent_session_id()
            environment = deployed_environment(vars(session))
        except BaseException as exc:
            cleanup_id = acquired.get("session_id") or session_id
            if cleanup_id is not None and acquired.get("agent_session_id"):
                try:
                    close_session(
                        session_id=cleanup_id,
                        expected_agent_session_id=acquired.get("agent_session_id"),
                        undeploy=True,
                        expected_session_dir=acquired.get("session_dir") or trial_dir,
                        status="error",
                    )
                except Exception as cleanup_error:  # noqa: BLE001 - preserve original error
                    exc.add_note(
                        f"Failed to clean up partial session {cleanup_id}: {cleanup_error}"
                    )
            raise
        preinjected = image_lab is not None and image_lab.case is not None
        with self._guards[session_id]:
            self._closing.discard(session_id)
            self._owners[session_id] = agent_session_id
            for key in self._pending_recovery.copy():
                if key[0] == session_id and key[1] != agent_session_id:
                    self._pending_recovery.pop(key)
                    logging.getLogger(__name__).warning(
                        "Retiring scheduler recovery for replaced session %s (agent %s)",
                        *key,
                    )
            self._started[session_id] = (resolved, preinjected)
        return TrialHandle(
            session_id=session_id,
            trial_dir=trial_dir,
            resources=[Resource(kind="nika_session", id=session_id)],
            agent_session_id=agent_session_id,
            benchmark_fingerprint=fingerprint,
            environment=environment,
        )

    def _deploy(self, request, task, scenario, size, plan, image_lab) -> str:
        """Deploy the trial's environment and return its session ID."""
        if image_lab is not None:
            # Firecracker execution: the lab was restored from a lab image.
            return image_lab.attach(
                session_id=request.session_id,
                result_dir=request.result_dir,
                session_dir=request.trial_dir,
            )
        traffic: _TrafficOptions = {}
        if plan.activates("background"):
            traffic["defer_background_traffic"] = True
        if plan.activates("business"):
            traffic["defer_business_traffic"] = True
        return start_net_env(
            scenario,
            size,
            redeploy=True,
            result_dir=request.result_dir,
            session_tag=request.session_tag,
            session_id=request.session_id,
            session_dir=request.trial_dir,
            telemetry=task.get("telemetry"),
            traffic=task.get("traffic"),
            **{key: task.get(key) for key in DEPLOY_KEYS},
            **traffic,
        )

    def _verify(self, handle: TrialHandle, *, stop: bool = False) -> None:
        sid = handle.session_id
        if not stop and sid in self._closing:
            raise EngineError(f"Trial {sid} is closing")
        if sid in self._owners and self._owners[sid] != handle.agent_session_id:
            raise EngineError(f"Trial {sid} belongs to another agent")
        if handle.agent_session_id or stop:
            try:
                row = SessionStore().get_session(sid)
            except FileNotFoundError:
                return
            if row.get("agent_session_id") != handle.agent_session_id:
                raise EngineError(f"Trial {sid} was replaced")

    def begin(self, handle: TrialHandle) -> AgentTask:
        with self._guards[handle.session_id]:
            self._verify(handle)
            return self._begin(handle)

    def _begin(self, handle: TrialHandle) -> AgentTask:
        """Prepare the task's timeline and its initial agent description.

        The frontend opens the gateway before releasing the timeline through
        schedule_operation. The engine owns injection, traffic, and recovery.
        """
        session_id = handle.session_id
        try:
            resolved, preinjected = self._started[session_id]
        except KeyError:
            raise EngineError(
                f"trial {session_id} was not started by this engine"
            ) from None
        from nika.execution.schedule import SessionScheduler
        from nika.remote.config import is_remote_enabled
        from nika.remote.schedule import RemoteSessionScheduler
        from nika.schedule import schedule_for_task

        scheduler_type = (
            RemoteSessionScheduler if is_remote_enabled() else SessionScheduler
        )
        task = resolved.task
        scheduler = scheduler_type(
            session_id,
            schedule_for_task(task),
            traffic=task.get("traffic"),
            expected_root_causes=resolved.expected_root_causes,
            restored=preinjected,
        )
        self._schedulers[session_id] = scheduler
        scheduler.prepare()
        session = Session().load_running_session(session_id=session_id)
        task_description = getattr(session, "task_description", None)
        if not task_description:
            raise EngineError(f"trial {session_id} has no task description")
        return AgentTask(task_description=task_description, scheduled=True)

    def schedule_operation(
        self, handle: TrialHandle, operation: ScheduleOperation
    ) -> dict[str, Any]:
        """Drive or observe the timeline on the engine's lab controller.

        Once the agent may start, the engine reads the fault's presence after
        a short delay; ``stop_trial`` reads it again before recovery.
        """
        with self._guards[handle.session_id]:
            self._verify(handle)
            scheduler = self._schedulers[handle.session_id]
        if operation == "start":
            with self._guards[handle.session_id]:
                self._verify(handle)
                scheduler.start()
        elif operation == "agent-ready":
            scheduler.wait_agent_start()
            with self._guards[handle.session_id]:
                self._verify(handle)
                if self._schedulers.get(handle.session_id) is not scheduler:
                    raise EngineError("Schedule replaced")
                if (
                    scheduler.plan is not None
                    and scheduler.plan.static
                    and bound_injected_failure(handle.session_id) is None
                ):
                    bind_session_dir(handle.trial_path)
                    log_presence_check(
                        presence_record(self._fault_check(handle), "post_inject")
                    )
                self._watch_presence(handle)
        elif operation != "status":
            raise ValueError(f"Unknown schedule operation: {operation}")
        return scheduler.status()

    def agent_endpoints(
        self, handle: TrialHandle, request: GatewayRequest
    ) -> AgentEndpoints:
        """Open the trial's MCP gateway; it serves this release's tools.

        With NIKA Remote, the lab host runs the gateway next to the lab.
        """
        from nika.mcp.gateway.phase import phase_advance_token
        from nika.mcp.gateway.session_registry import get_session
        from nika.runtime.factory import resolve_backend
        from nika.utils.agent_session_id import resolve_agent_session_id
        from nika.utils.session_store import SessionStore

        session_id = handle.session_id
        self._verify(handle)
        row = SessionStore().get_session(session_id)
        resolve_agent_session_id(row)
        scenario = str(row.get("scenario_name") or "")
        backend = resolve_backend(row)
        servers = session_mcp_servers(row, scenario_name=scenario, backend=backend)
        with self._guards[handle.session_id]:
            self._verify(handle)
            if remote_lab():
                from nika.remote.client import RemoteClient

                attach = RemoteClient().mcp_attach(
                    session_id,
                    access=request.access,
                    tool_call_limits=request.tool_call_limits,
                )
                return AgentEndpoints(
                    gateway_url=attach.gateway_base_url,
                    agent_url=attach.gateway_base_url,
                    session_token=attach.session_token,
                    phase_token=attach.phase_token,
                    servers=servers,
                )
            manager = self._gateways.open(
                session_id,
                scenario_name=scenario,
                host=request.bind_host,
                sandbox=request.sandbox,
                sandbox_agent_host=request.agent_host or SANDBOX_GATEWAY_AGENT_HOST,
                backend=backend,
                access=request.access,
                tool_call_limits=request.tool_call_limits,
            )
            try:
                self._verify(handle)
            except BaseException:
                self._gateways.close(session_id)
                raise
            gateway_session = get_session(session_id)
            if gateway_session is None:
                raise EngineError(f"Gateway session {session_id} is unavailable")
            return AgentEndpoints(
                gateway_url=manager.base_url,
                agent_url=manager.agent_url or manager.base_url,
                session_token=gateway_session.access_token,
                phase_token=phase_advance_token(session_id),
                servers=servers,
            )

    def close_agent_endpoints(self, handle: TrialHandle) -> None:
        with self._guards[handle.session_id]:
            self._verify(handle)
            if self._gateways.close(handle.session_id) or not remote_lab():
                return
            from nika.remote.client import RemoteClient

            RemoteClient().mcp_detach(handle.session_id)

    def _watch_presence(self, handle: TrialHandle) -> None:
        watch = PresenceWatch(
            handle.session_id,
            handle.trial_path,
            check=lambda: self._fault_check(handle),
        )
        if self._presence.setdefault(handle.session_id, watch) is watch:
            try:
                watch.start()
                self._verify(handle)
            except BaseException:
                if self._presence.get(handle.session_id) is watch:
                    self._presence.pop(handle.session_id)
                watch.cancel()
                raise

    def _finish_presence(self, handle: TrialHandle, *, read: bool) -> None:
        """Log the remaining reads before recovery, or skip them."""
        watch = self._presence.pop(handle.session_id, None)
        if watch is None:
            return
        if read:
            watch.finish()
        else:
            watch.cancel()

    def _fault_check(self, handle: TrialHandle) -> FaultCheck:
        session_id = handle.session_id
        anomaly = anomaly_expected(handle.trial_path)
        bound = bound_injected_failure(session_id)
        if bound is None and not anomaly:
            return FaultCheck(
                result="not_applicable",
                fault="healthy",
                evidence={"reason": "no fault injected"},
            )
        if bound is None and anomaly and remote_lab():
            try:
                from nika.remote.client import RemoteClient

                raw = RemoteClient().fault_artifact(session_id)
            except Exception as exc:  # noqa: BLE001 - record a failed bounded read
                raw = {"present": False, "error": f"{type(exc).__name__}: {exc}"}
        else:
            raw = recheck_bound_artifact(session_id)
        error = str(raw.get("error") or "")
        if raw.get("not_applicable"):
            result = "not_applicable"
        elif raw.get("present"):
            result = "present"
        elif raw.get("unbound") or (error and error != "fault artifact absent"):
            result = "error"
        else:
            result = "absent"
        return FaultCheck(
            result=result,
            fault=raw.get("fault"),
            evidence=raw.get("evidence") or {},
            error=raw.get("error"),
        )

    def score(
        self,
        handle: TrialHandle,
        *,
        infra_evidence: bool = False,
        release: str | None = None,
    ) -> Scores:
        """Grade the trial's submission; the frontend writes the results file."""
        if handle.agent_session_id:
            from nika.utils.session_artifacts import RUN_FILENAME, read_json_record

            record = read_json_record(handle.trial_path / RUN_FILENAME)
            if record and record.get("agent_session_id") != handle.agent_session_id:
                raise EngineError("Trial replaced before grading")
        return grade_trial(
            handle.trial_path,
            infra_evidence=infra_evidence,
        )

    def stop_trial(
        self, handle: TrialHandle, *, status: TrialStopStatus = "finished"
    ) -> None:
        """Read the fault's presence, recover the timeline, and tear down the lab.

        An aborted trial (interrupt or worker timeout) skips the reads, so
        cleanup finishes within the worker's grace period.
        """
        with SessionStore().generation_guard(handle.session_id):
            with self._guards[handle.session_id]:
                self._verify(handle, stop=True)
                self._closing.add(handle.session_id)
            from nika.execution.session_close import selected_owner

            with selected_owner({"agent_session_id": handle.agent_session_id}):
                self._drain(handle, status)

    def _drain(self, handle: TrialHandle, status: str):
        key = (handle.session_id, handle.agent_session_id)
        scheduler = self._schedulers.pop(
            handle.session_id, None
        ) or self._pending_recovery.pop(key, None)
        try:
            try:
                self._finish_presence(handle, read=status != "aborted")
            finally:
                if scheduler is not None:
                    try:
                        scheduler.close()
                    except BaseException:
                        if getattr(scheduler, "recovery_complete", False) is not True:
                            self._pending_recovery[key] = scheduler
                        raise
        finally:
            self._stop_trial(handle, status=status)

    def _stop_trial(self, handle: TrialHandle, *, status: str) -> None:
        self._started.pop(handle.session_id, None)
        try:
            self._gateways.close(handle.session_id)
        finally:
            close_session(
                session_id=handle.session_id,
                undeploy=True,
                session_dir=handle.trial_path,
                status=status,  # type: ignore[arg-type]
            )
