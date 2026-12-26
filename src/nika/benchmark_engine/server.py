"""HTTP service of a benchmark engine container (contract B).

It serves the lifecycle operations under ``/v<API version>/<operation>``. Only
the frontend calls it: every request carries the run's engine token. The
agent reaches the MCP gateway that ``agent_endpoints`` opens for its trial,
with that trial's own tokens.

``start_trial``, ``begin``, and ``stop_trial`` take minutes, so they answer at
once with the trial's state and run in the background; the frontend polls
``trial_status``. No request stays open while an environment deploys.
"""

from __future__ import annotations

import hmac
import logging
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any, get_args

import uvicorn
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from nika import engine_protocol
from nika.benchmark_engine.engine import BenchmarkEngine
from nika.engine_protocol import (
    API_VERSION,
    ATTEMPT_FENCED_HEADER,
    ENGINE_TOKEN_HEADER,
    AgentTask,
    EngineError,
    FailureOutcome,
    GatewayRequest,
    LifecycleProtocol,
    ScheduleOperation,
    TrialHandle,
    TrialRequest,
    TrialState,
    TrialStatus,
    TrialStopStatus,
)
from nika.utils.errors import NikaContractError, http_status_for

_VALID_STOP_STATUSES: frozenset[str] = frozenset(get_args(TrialStopStatus))
_VALID_SCHEDULE_OPS: frozenset[str] = frozenset(get_args(ScheduleOperation))

logger = logging.getLogger("nika.benchmark_engine")

_Operation = Callable[[dict[str, Any]], BaseModel | dict | None]

# States from which ``start_trial`` starts a new attempt, such as a retry.
_RESTARTABLE: frozenset[TrialState] = frozenset({"stopped", "failed"})


def _outcome(error: BaseException) -> FailureOutcome:
    return error.outcome if isinstance(error, EngineError) else "infra_failed"


def _require_arg(args: dict[str, Any], key: str) -> Any:
    if key not in args:
        raise NikaContractError(f"Missing required field {key!r}.")
    return args[key]


def _validate_schedule_operation(raw: Any) -> ScheduleOperation:
    op = str(raw)
    if op not in _VALID_SCHEDULE_OPS:
        raise ValueError(f"Unknown schedule operation: {op}")
    return op  # type: ignore[return-value]


class _Trial:
    """One trial's state; its engine work runs in FIFO order, one operation at a time."""

    def __init__(self, session_id: str, state: TrialState) -> None:
        self.session_id = session_id
        self.state: TrialState = state
        self.attempt: str | None = None
        self.reused = False
        self.handle: TrialHandle | None = None
        self.task: AgentTask | None = None
        self.error: BaseException | None = None
        self.queue: deque[tuple[str, Callable[[], Any], TrialState]] = deque()
        self.running = False

    def verify(self, handle: TrialHandle):
        if self.handle is None:
            if handle.agent_session_id:
                raise EngineError("Trial has no matching deployed handle")
        elif (
            self.handle.agent_session_id != handle.agent_session_id
            or self.handle.trial_path != handle.trial_path
        ):
            raise EngineError("Trial belongs to another attempt")

    def status(self) -> TrialStatus:
        error = self.error
        return TrialStatus(
            session_id=self.session_id,
            state=self.state,
            handle=self.handle,
            task=self.task,
            error=str(error) if error is not None else None,
            error_type=type(error).__name__ if error is not None else None,
            outcome=_outcome(error) if error is not None else None,
        )


class _Trials:
    """Runs the long lifecycle operations in the background, per trial.

    Repeating ``start_trial``, ``begin``, or ``stop_trial`` returns the trial's
    current state instead of redoing the work, so the frontend can resend one
    after a dropped connection. A ``stop_trial`` sent while the trial deploys
    or prepares waits for that work, then tears the environment down.
    """

    def __init__(self, engine: LifecycleProtocol) -> None:
        self._engine = engine
        self._trials: dict[str, _Trial] = {}
        self._retired: set[tuple[str, str]] = set()
        self._lock = threading.Lock()

    def start(self, args: dict[str, Any]) -> TrialStatus:
        request = TrialRequest.model_validate(_require_arg(args, "request"))
        if request.task is not None:
            # A pinned engine runs only its release's own tasks.
            raise EngineError(
                "This benchmark engine starts release tasks by task_id; it does "
                "not accept task rows."
            )
        session_id = request.session_id
        if not session_id:
            raise EngineError("start_trial needs the session_id the frontend chose")
        with self._lock:
            trial = self._trials.get(session_id)
            attempt = args.get("attempt")
            if attempt and (session_id, attempt) in self._retired:
                raise FileExistsError("Deployment attempt already retired")
            if trial and attempt and trial.attempt == attempt:
                return trial.status()
            if trial and attempt and (trial.state not in _RESTARTABLE or trial.running):
                raise FileExistsError("Trial belongs to another deployment")
            if trial is None or (trial.state in _RESTARTABLE and not trial.running):
                if trial and trial.attempt:
                    self._retired.add((session_id, trial.attempt))
                previous = trial
                trial = _Trial(session_id, "deploying")
                trial.reused = previous is not None
                trial.attempt = attempt
                self._trials[session_id] = trial
                self._run(
                    trial,
                    "start_trial",
                    lambda: self._deploy(request, attempt),
                    done="deployed",
                )
            return trial.status()

    def _deploy(self, request: TrialRequest, attempt: str | None) -> TrialHandle:
        from nika.utils.session_store import launcher_nonce

        token = launcher_nonce.set(attempt)
        try:
            return self._engine.start_trial(request)
        finally:
            launcher_nonce.reset(token)

    def begin(self, args: dict[str, Any]) -> TrialStatus:
        handle = TrialHandle.model_validate(_require_arg(args, "handle"))
        with self._lock:
            trial = self._get(handle.session_id, args.get("attempt"))
            trial.verify(handle)
            if trial.state == "deploying":
                raise EngineError(f"trial {trial.session_id} is still deploying")
            if trial.state == "deployed":
                trial.state = "preparing"
                self._run(
                    trial,
                    "begin",
                    lambda: self._engine.begin(trial.handle or handle),
                    done="ready",
                )
            return trial.status()

    def stop(self, args: dict[str, Any]) -> TrialStatus:
        handle = TrialHandle.model_validate(_require_arg(args, "handle"))
        raw_status = str(args.get("status") or "finished")
        if raw_status not in _VALID_STOP_STATUSES:
            raise ValueError(f"Unsupported trial stop status {raw_status!r}")
        status: TrialStopStatus = raw_status  # type: ignore[assignment]
        with self._lock:
            trial = self._trials.get(handle.session_id)
            attempt = args.get("attempt")
            if attempt:
                if trial is None or trial.attempt != attempt:
                    self._retired.add((handle.session_id, attempt))
                    if trial is None or (
                        trial.state in _RESTARTABLE and not trial.running
                    ):
                        return TrialStatus(
                            session_id=handle.session_id, state="stopped"
                        )
                    raise EngineError("Deployment attempt changed")
                if handle.agent_session_id:
                    trial.verify(handle)
            elif trial is not None:
                # A legacy first start can be explicitly finished while pending.
                # An abandonment or a reused slot always needs its own identity.
                unbound = trial.handle is None and (
                    trial.reused or status != "finished"
                )
                if not handle.agent_session_id and (
                    unbound or (trial.reused and trial.attempt)
                ):
                    raise EngineError("Missing deployment attempt")
                trial.verify(handle)
            if trial is None:
                # Not started through this service, e.g. before a restart.
                trial = _Trial(handle.session_id, "stopping")
                trial.handle = handle
                self._trials[handle.session_id] = trial
            elif trial.state in ("stopping", "stopped"):
                return trial.status()
            trial.state = "stopping"
            trial.error = None
            self._run(
                trial,
                "stop_trial",
                lambda: (
                    self._engine.stop_trial(trial.handle, status=status)
                    if trial.handle
                    else None
                ),
                done="stopped",
            )
            return trial.status()

    def active(self, args: dict) -> TrialHandle:
        handle = TrialHandle.model_validate(_require_arg(args, "handle"))
        with self._lock:
            trial = self._get(handle.session_id, args.get("attempt"))
            trial.verify(handle)
            if trial.state in ("stopping", "stopped", "failed"):
                raise EngineError("Trial is closing")
        return handle

    def status(self, args: dict[str, Any]) -> TrialStatus:
        session_id = str(_require_arg(args, "session_id"))
        with self._lock:
            trial = self._get(session_id, args.get("attempt"))
            agent = args.get("agent_session_id")
            if (
                agent
                and trial.handle
                and trial.handle.agent_session_id
                and trial.handle.agent_session_id != agent
            ):
                raise EngineError("Deployment owner changed")
            return trial.status()

    def checked_handle(self, args: dict) -> TrialHandle:
        handle = TrialHandle.model_validate(_require_arg(args, "handle"))
        if attempt := args.get("attempt"):
            with self._lock:
                self._get(handle.session_id, attempt).verify(handle)
        return handle

    def _get(self, session_id: str, attempt: str | None = None) -> _Trial:
        trial = self._trials.get(session_id)
        if attempt and (
            (session_id, attempt) in self._retired
            or not trial
            or trial.attempt != attempt
        ):
            raise EngineError("Deployment attempt changed")
        if trial is None:
            raise FileNotFoundError(f"Trial {session_id!r} not found")
        return trial

    def _run(
        self,
        trial: _Trial,
        operation: str,
        work: Callable[[], Any],
        *,
        done: TrialState,
    ) -> None:
        """Reserve FIFO execution order under ``self._lock`` and ensure one worker."""
        trial.queue.append((operation, work, done))
        if trial.running:
            return
        trial.running = True
        try:
            threading.Thread(
                target=self._drain,
                args=(trial,),
                name=f"{operation}-{trial.session_id}",
                daemon=True,
            ).start()

        except RuntimeError:
            trial.queue.pop()
            trial.running = False
            if trial.handle is None:
                self._trials.pop(trial.session_id, None)
            else:
                trial.state = "deployed" if operation == "begin" else "failed"
            raise

    def _drain(self, trial: _Trial) -> None:
        try:
            while True:
                with self._lock:
                    if not trial.queue:
                        trial.running = False
                        return
                    operation, work, done = trial.queue.popleft()
                result: Any = None
                error: BaseException | None = None
                try:
                    result = work()
                except BaseException as exc:
                    logger.exception(
                        "engine operation %s failed for trial %s",
                        operation,
                        trial.session_id,
                    )
                    error = exc
                with self._lock:
                    if isinstance(result, TrialHandle):
                        trial.handle = result
                    elif isinstance(result, AgentTask):
                        trial.task = result
                    if trial.state != "stopping" or done == "stopped":
                        trial.state = done if error is None else "failed"
                        trial.error = error
                    if not trial.queue:
                        trial.running = False
                        return
        except BaseException:
            with self._lock:
                trial.running = False
            raise


def engine_operations(engine: LifecycleProtocol) -> dict[str, _Operation]:
    """The lifecycle operations *engine* serves, by name."""
    trials = _Trials(engine)
    return {
        "describe": lambda a: engine.describe(a.get("release")),
        "list_tasks": lambda a: engine.list_tasks(
            _require_arg(a, "release"), _require_arg(a, "split")
        ),
        "start_trial": trials.start,
        "begin": trials.begin,
        "trial_status": trials.status,
        "agent_endpoints": lambda a: engine.agent_endpoints(
            trials.active(a), GatewayRequest.model_validate(_require_arg(a, "request"))
        ),
        "close_agent_endpoints": lambda a: engine.close_agent_endpoints(
            trials.checked_handle(a)
        ),
        "schedule_operation": lambda a: engine.schedule_operation(
            trials.active(a),
            _validate_schedule_operation(_require_arg(a, "operation")),
        ),
        "score": lambda a: engine.score(
            trials.checked_handle(a),
            infra_evidence=bool(a.get("infra_evidence")),
            release=a.get("release"),
        ),
        "stop_trial": trials.stop,
    }


def _authorized(headers: dict[bytes, bytes], token: str) -> bool:
    if not token:
        return False
    raw = headers.get(ENGINE_TOKEN_HEADER.lower().encode(), b"")
    try:
        presented = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return hmac.compare_digest(presented, token)


def create_engine_app(engine: LifecycleProtocol, *, token: str) -> Starlette:
    """Return the engine's ASGI app: the lifecycle operations."""
    operations = engine_operations(engine)

    async def operation(request: Request) -> JSONResponse:
        if not _authorized(dict(request.scope.get("headers") or []), token):
            return JSONResponse({"error": "invalid engine token"}, status_code=401)
        name = request.path_params["operation"]
        handler = operations.get(name)
        if handler is None:
            return JSONResponse(
                {"error": f"unknown operation {name!r}"}, status_code=404
            )
        try:
            args = await request.json()
            if not isinstance(args, dict):
                raise NikaContractError("Engine request body must be a JSON object.")
            result = await run_in_threadpool(handler, args)
        except Exception as exc:
            code = http_status_for(exc)
            if code >= 500:
                logger.exception("engine operation %s failed", name)
            return JSONResponse(
                {
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "outcome": _outcome(exc),
                },
                status_code=code,
            )
        return JSONResponse(
            {
                "result": result.model_dump(mode="json")
                if isinstance(result, BaseModel)
                else result
            }
        )

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse(
            {"status": "ok", "api": API_VERSION}, headers={ATTEMPT_FENCED_HEADER: "1"}
        )

    async def fenced(request: Request) -> JSONResponse:
        response = await operation(request)
        response.headers[ATTEMPT_FENCED_HEADER] = "1"
        return response

    return Starlette(
        routes=[
            Route("/health", health),
            *(
                Route(f"/v{version}/{{operation}}", fenced, methods=["POST"])
                for version in sorted(engine_protocol.SUPPORTED_API_VERSIONS)
            ),
        ]
    )


def _exit_with_parent(pid: int, interval_sec: float = 5.0) -> None:
    """End this process once the frontend process *pid* is gone."""

    def watch() -> None:
        while True:
            time.sleep(interval_sec)
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                logger.warning("frontend process %s exited; stopping", pid)
                os._exit(0)
            except PermissionError:
                pass

    threading.Thread(target=watch, name="frontend-watch", daemon=True).start()


def serve_engine(
    *, host: str, port: int, token: str, parent_pid: int | None = None
) -> None:
    """Serve this NIKA's benchmark engine over HTTP (blocking)."""
    from nika.config import bootstrap_environment
    from nika.execution.monitoring_hooks import is_monitoring_hook_registered
    from nika.remote.server import configure_host_logging
    from nika.utils.logger import ENV_ENGINE_SERVER

    bootstrap_environment()
    os.environ[ENV_ENGINE_SERVER] = "1"
    configure_host_logging()
    logging.getLogger("nika.benchmark_engine").addHandler(logging.StreamHandler())
    if not is_monitoring_hook_registered():
        logger.warning(
            "resource monitoring hook is not registered; call "
            "ensure_monitoring_hooks_registered() before serve_engine() to "
            "enable resource_metrics"
        )
    if parent_pid:
        _exit_with_parent(parent_pid)
    app = create_engine_app(BenchmarkEngine(), token=token)
    logger.warning("benchmark engine listening on http://%s:%s", host, port)
    uvicorn.run(app, host=host, port=port, log_level="warning")
