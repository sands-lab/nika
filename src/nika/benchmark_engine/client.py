"""Frontend client of a benchmark engine container (contract B)."""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from pydantic import BaseModel

from nika import engine_protocol
from nika.benchmark_engine.protocol import (
    API_VERSION,
    ENGINE_TOKEN_HEADER,
    AgentEndpoints,
    AgentTask,
    EngineDescription,
    EngineError,
    FaultCheck,
    GatewayRequest,
    Scores,
    TaskList,
    TrialHandle,
    TrialRequest,
    TrialState,
    TrialStatus,
)
from nika.engine_protocol import ATTEMPT_FENCED_HEADER, negotiate_api_version
from nika.utils.session_resolve import TrialAbsent

if TYPE_CHECKING:
    from nika.benchmark_engine.container import EngineContainer
    from nika.release.catalog import BenchmarkRelease


_M = TypeVar("_M", bound=BaseModel)

# Ceiling for one request. The long operations answer at once, so only the
# short ones (gateway, fault check, scoring) come close to it.
_REQUEST_TIMEOUT_SEC = 600.0
# Status requests answer at once; a slow one counts as unreachable.
_STATUS_TIMEOUT_SEC = 30.0
# Deploying or preparing a large environment takes up to 30 minutes.
SETTLE_TIMEOUT_SEC = 3600.0
# How long the engine may stay unreachable before a trial fails.
_UNREACHABLE_SEC = 60.0
_POLL_MIN_SEC = 0.05
_POLL_MAX_SEC = 2.0
# The states a trial passes through on its way to the agent.
_PROGRESS: tuple[TrialState, ...] = ("deploying", "deployed", "preparing", "ready")
# A proxy in front of the engine answers these when the engine did not.
_GATEWAY_ERRORS = frozenset({502, 503, 504})


class TrialConflict(FileExistsError, EngineError):
    """A definitive refusal of a deployment."""

    outcome = "infra_failed"


class DeploymentMismatch(EngineError):
    """The upstream reply cannot confirm the requested deployment."""


class _Unreachable(EngineError):
    """The engine did not answer; repeating the request is safe."""


def _status_error(status: TrialStatus) -> Exception:
    message = f"benchmark engine trial {status.session_id} failed: {status.error}"
    if status.error_type == "TrialAbsent":
        return TrialAbsent(message)
    if status.error_type == "FileNotFoundError":
        return FileNotFoundError(message)
    if status.error_type == "FileExistsError":
        return FileExistsError(message)
    return EngineError(message, outcome=status.outcome or "infra_failed")


def verify_status_owner(
    status: TrialStatus, session_id: str, agent_session_id: str | None = None
) -> None:
    """Reject a reply for another deployment, including an already stopped one."""
    handle = status.handle
    if status.session_id != session_id or (handle and handle.session_id != session_id):
        raise DeploymentMismatch("Deployment session changed")
    # Older engines omit agent_session_id.
    if (
        agent_session_id
        and handle
        and handle.agent_session_id
        and handle.agent_session_id != agent_session_id
    ):
        raise DeploymentMismatch("Deployment owner changed")


def _settled(status: TrialStatus, until: TrialState | None) -> bool:
    """True once *status* reached *until*; raises when it cannot get there."""
    if until is None:
        # Recovery needs the handle even when deployment failed.
        return status.state != "deploying"
    if status.state == until:
        return True
    if status.state == "failed":
        raise _status_error(status)
    if until not in _PROGRESS:
        return False
    if status.state not in _PROGRESS:
        raise EngineError(f"benchmark engine trial {status.session_id} was stopped")
    return _PROGRESS.index(status.state) >= _PROGRESS.index(until)


class EngineClient:
    """Calls a benchmark engine over HTTP; implements ``LifecycleProtocol``.

    ``start_trial``, ``begin``, and ``stop_trial`` start the work on the
    engine and poll the trial's state until it settles, so no request stays
    open while an environment deploys and a dropped connection only costs a
    repeated request.
    """

    def __init__(
        self,
        base_url: str,
        *,
        token: str,
        headers: dict[str, str] | None = None,
        container: EngineContainer | None = None,
        api_version: int = API_VERSION,
    ) -> None:
        self.api_version = negotiate_api_version([api_version])
        self._api_release: str | None = None
        self.release_description: EngineDescription | None = None
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._lock = threading.Lock()
        self._attempt_fenced = False
        # Sent with every request, e.g. to the lab host that forwards it.
        self.headers = dict(headers or {})
        self.container = container
        self._handle_attempts: dict[int, tuple[TrialHandle, str]] = {}
        self._used_nonces: set[tuple[str, str]] = set()
        self._pending_aborts: dict[tuple[str, str], dict] = {}

    def __getstate__(self) -> dict[str, Any]:
        """Spawned trial workers inherit the connection, not live handles."""
        with self._lock:
            state = vars(self).copy()
            del state["_lock"]
            state.update(
                _handle_attempts={},
                _pending_aborts={},
                _used_nonces=self._used_nonces.copy(),
            )
            return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        vars(self).update(state)
        self._lock = threading.Lock()

    @property
    def attempt_fenced(self) -> bool:
        with self._lock:
            return self._attempt_fenced

    def _attempt_for(self, handle: TrialHandle) -> str | None:
        with self._lock:
            entry = self._handle_attempts.get(id(handle))
            return entry[1] if entry and entry[0] is handle else None

    def _payload(self, handle: TrialHandle, **fields: Any) -> dict[str, Any]:
        payload = {"handle": handle.model_dump(mode="json"), **fields}
        if attempt := self._attempt_for(handle):
            payload["attempt"] = attempt
        return payload

    def _open(self, request: urllib.request.Request, *, timeout: float) -> Any:
        return urllib.request.urlopen(request, timeout=timeout)

    def _call(
        self,
        operation: str,
        payload: dict[str, Any],
        *,
        timeout: float = _REQUEST_TIMEOUT_SEC,
    ) -> Any:
        request = urllib.request.Request(
            f"{self.base_url}/v{self.api_version}/{operation}",
            data=json.dumps(payload).encode(),
            method="POST",
            headers={
                **self.headers,
                "Content-Type": "application/json",
                ENGINE_TOKEN_HEADER: self.token,
            },
        )
        try:
            with self._open(request, timeout=timeout) as resp:
                with self._lock:
                    self._attempt_fenced = (
                        resp.headers.get(ATTEMPT_FENCED_HEADER) == "1"
                    )
                return json.loads(resp.read().decode() or "{}").get("result")
        except urllib.error.HTTPError as exc:
            with self._lock:
                self._attempt_fenced = exc.headers.get(ATTEMPT_FENCED_HEADER) == "1"
            if exc.code in _GATEWAY_ERRORS:
                raise _Unreachable(
                    f"benchmark engine at {self.base_url} is unreachable: {exc}"
                ) from exc
            try:
                body = json.loads(exc.read().decode() or "{}")
            except json.JSONDecodeError:
                body = {}
            message = f"benchmark engine {operation} failed: {body.get('error') or exc}"
            if body.get("error_type") == "TrialAbsent":
                raise TrialAbsent(message) from exc
            if body.get("error_type") == "FileNotFoundError":
                raise FileNotFoundError(message) from exc
            if body.get("error_type") == "FileExistsError":
                raise TrialConflict(message) from exc
            raise EngineError(
                message, outcome=body.get("outcome") or "infra_failed"
            ) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise _Unreachable(
                f"benchmark engine at {self.base_url} is unreachable: {exc}"
            ) from exc

    def _model(self, model: type[_M], operation: str, payload: dict[str, Any]) -> _M:
        return model.model_validate(self._call(operation, payload))

    def _status(self, operation: str, payload: dict[str, Any]) -> TrialStatus:
        """Send a trial request, repeating it while the engine is unreachable."""
        deadline = time.monotonic() + _UNREACHABLE_SEC
        delay = _POLL_MIN_SEC
        while True:
            try:
                raw = self._call(operation, payload, timeout=_STATUS_TIMEOUT_SEC)
                return TrialStatus.model_validate(raw)
            except _Unreachable:
                if time.monotonic() >= deadline:
                    raise
            time.sleep(delay)
            delay = min(delay * 2, _POLL_MAX_SEC)

    def _await(
        self, operation: str, payload: dict[str, Any], until: TrialState | None
    ) -> TrialStatus:
        """Start a long operation, then poll the trial's state until it settles."""
        target = payload.get("handle") or payload.get("request") or payload
        sid = target["session_id"]
        agent = target.get("agent_session_id")
        status = self._status(operation, payload)
        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        delay = _POLL_MIN_SEC
        poll = {"session_id": sid}
        if "attempt" in payload:
            poll["attempt"] = payload["attempt"]
        if agent:
            poll["agent_session_id"] = agent
        while True:
            verify_status_owner(status, sid, agent)
            if _settled(status, until):
                return status
            if time.monotonic() >= deadline:
                raise EngineError(
                    f"benchmark engine trial {sid} did not reach {until or 'a deployment outcome'} "
                    f"after {SETTLE_TIMEOUT_SEC:.0f}s (state: {status.state})"
                )
            time.sleep(delay)
            delay = min(delay * 2, _POLL_MAX_SEC)
            status = self._status("trial_status", poll)

    def select_release_api(self, release: BenchmarkRelease) -> None:
        """Bind the client to a resolved manifest before its first request."""
        pin = release.manifest.get("engine")
        if pin:
            self.api_version = negotiate_api_version([pin["api"]["version"]])
        self._api_release = release.version
        self.release_description = None

    def describe(self, release: str | None = None) -> EngineDescription:
        # Lifecycle factories that only receive the release name still need
        # its pin before making their first HTTP request.
        if (
            release
            and release != self._api_release
            and len(engine_protocol.SUPPORTED_API_VERSIONS) > 1
        ):
            from nika.release.catalog import list_releases, load_release

            if release in list_releases():
                self.select_release_api(
                    load_release(release, split=None, read_tasks=False)
                )
        return self._model(EngineDescription, "describe", {"release": release})

    def list_tasks(self, release: str, split: str) -> TaskList:
        return self._model(TaskList, "list_tasks", {"release": release, "split": split})

    def start_trial(self, request: TrialRequest) -> TrialHandle:
        if request.session_id is None:
            from nika.utils.session_id import make_session_id

            # The frontend names the trial so it can ask about, and stop, a
            # deployment whose answer never reached it.
            request = request.model_copy(
                update={"session_id": make_session_id(session_tag=request.session_tag)}
            )
        sid = request.session_id
        assert sid is not None
        with self._lock:
            pending_aborts = [
                (key, payload)
                for key, payload in self._pending_aborts.items()
                if key[0] == sid
            ]
        for key, pending in pending_aborts:
            try:
                self._await("stop_trial", pending, "stopped")
            except EngineError as exc:
                if not str(exc).endswith(
                    (
                        "Deployment attempt changed",
                        "Deployment changed",
                        "Deployment attempt already retired",
                        "Retired deployment",
                    )
                ):
                    raise
            with self._lock:
                self._pending_aborts.pop(key, None)
        from nika.utils.session_store import launcher_nonce

        nonce = launcher_nonce.get()
        with self._lock:
            attempt = (
                nonce
                if nonce and (sid, nonce) not in self._used_nonces
                else secrets.token_hex(16)
            )
            self._used_nonces.add((sid, attempt))
        try:
            status = self._await(
                "start_trial",
                {"request": request.model_dump(mode="json"), "attempt": attempt},
                "deployed",
            )
        except FileExistsError:
            # The session belongs to another deployment. Never stop it.
            raise
        except BaseException as exc:
            self._abandon(
                request, attempt=attempt, interrupted=not isinstance(exc, Exception)
            )
            raise
        if status.handle is None:
            self._abandon(request, attempt=attempt, interrupted=False)
            raise EngineError(
                f"benchmark engine trial {status.session_id} has no handle"
            )
        with self._lock:
            self._handle_attempts[id(status.handle)] = (status.handle, attempt)
        return status.handle

    def _abandon(
        self, request: TrialRequest, *, attempt: str, interrupted: bool
    ) -> None:
        """Ask the engine to tear down a deployment this frontend gave up on.

        It does not wait: the engine stops the trial once its deployment ends.
        """
        if request.session_id is None:
            return
        handle = TrialHandle(
            session_id=request.session_id, trial_dir=request.trial_dir or "."
        )
        payload = {
            "handle": handle.model_dump(mode="json"),
            "attempt": attempt,
            "status": "aborted" if interrupted else "error",
        }
        key = (request.session_id, attempt)
        with self._lock:
            self._pending_aborts[key] = payload
        try:
            result = self._call("stop_trial", payload, timeout=_STATUS_TIMEOUT_SEC)
            state = TrialStatus.model_validate(result)
            verify_status_owner(state, request.session_id)
            if state.state == "stopped":
                with self._lock:
                    self._pending_aborts.pop(key, None)
        except Exception:  # noqa: BLE001 - the deployment's own error matters more
            logging.getLogger(__name__).debug(
                "Failed to stop abandoned trial %s", request.session_id, exc_info=True
            )

    def stop_attempt(self, handle: TrialHandle, attempt: str, *, wait: bool) -> None:
        """Stop the deployment a dead worker requested, whether or not it started."""
        payload = {
            "handle": handle.model_dump(mode="json"),
            "attempt": attempt,
            "status": "aborted",
        }
        if wait:
            self._await("stop_trial", payload, "stopped")
        else:
            self._call("stop_trial", payload, timeout=_STATUS_TIMEOUT_SEC)

    def begin(self, handle: TrialHandle) -> AgentTask:
        status = self._await("begin", self._payload(handle), "ready")
        if status.task is None:
            raise EngineError(f"benchmark engine trial {status.session_id} has no task")
        return status.task

    def schedule_operation(self, handle: TrialHandle, operation: str) -> dict:
        return self._call(
            "schedule_operation",
            self._payload(handle, operation=operation),
            # ``agent-ready`` answers when the timeline releases the agent.
            timeout=SETTLE_TIMEOUT_SEC
            if operation == "agent-ready"
            else _REQUEST_TIMEOUT_SEC,
        )

    def agent_endpoints(
        self, handle: TrialHandle, request: GatewayRequest
    ) -> AgentEndpoints:
        return self._model(
            AgentEndpoints,
            "agent_endpoints",
            self._payload(handle, request=request.model_dump(mode="json")),
        )

    def close_agent_endpoints(self, handle: TrialHandle) -> None:
        self._call("close_agent_endpoints", self._payload(handle))

    def fault_check(self, handle: TrialHandle) -> FaultCheck:
        """Read the fault on an engine that does not report ``presence_checks``."""
        return self._model(FaultCheck, "fault_check", self._payload(handle))

    def score(
        self,
        handle: TrialHandle,
        *,
        infra_evidence: bool = False,
        release: str | None = None,
    ) -> Scores:
        return self._model(
            Scores,
            "score",
            self._payload(handle, infra_evidence=infra_evidence, release=release),
        )

    def stop_trial(self, handle: TrialHandle, *, status: str = "finished") -> None:
        # The agent sandbox runs on the frontend's host, outside the engine.
        cleanup_sandbox(handle)
        self.stop_engine_trial(handle, status=status)

    def stop_engine_trial(
        self, handle: TrialHandle, *, status: str = "finished"
    ) -> None:
        """Tear the trial down on the engine, without its agent sandbox."""
        payload = self._payload(handle, status=status)
        try:
            self._await("stop_trial", payload, "stopped")
        except FileExistsError:
            self._forget(handle)
            raise
        self._forget(handle)

    def _forget(self, handle: TrialHandle) -> None:
        with self._lock:
            self._handle_attempts.pop(id(handle), None)


def cleanup_sandbox(handle: TrialHandle) -> None:
    """Remove the trial's agent sandbox if a hard-killed agent left it behind.

    The frontend records the sandbox in the trial's ``run.json``.
    """
    from nika.execution.session_close import cleanup_session_sandbox
    from nika.utils.session_artifacts import RUN_FILENAME, read_json_record

    record = read_json_record(handle.trial_path / RUN_FILENAME)
    if (
        record is None
        or record.get("session_id", handle.session_id) != handle.session_id
    ):
        return
    if record.get("agent_session_id") != handle.agent_session_id:
        return
    cleanup_session_sandbox(record, session_id=handle.session_id)


def _default_engine_presence_check(session_id: str, session_dir: Path):
    from functools import partial

    from nika.benchmark_engine import benchmark_engine

    # A timer thread has its own context. Bind the trial's engine here.
    handle = TrialHandle(session_id=session_id, trial_dir=str(session_dir))
    engine = benchmark_engine()
    if not isinstance(engine, EngineClient):
        raise ValueError("An in-process engine must supply its own presence check")
    return partial(engine.fault_check, handle)


def _register_presence_check() -> None:
    from nika.execution.presence import register_default_presence_check

    register_default_presence_check(_default_engine_presence_check)


_register_presence_check()
