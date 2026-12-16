"""Serialize deployment generations at the boundary of a single engine."""

from __future__ import annotations

import hmac
import http.client
import json
import socket
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from nika import engine_protocol
from nika.benchmark_engine.client import (
    SETTLE_TIMEOUT_SEC,
    DeploymentMismatch,
    EngineClient,
    verify_status_owner,
)
from nika.benchmark_engine.protocol import (
    API_VERSION,
    ENGINE_TOKEN_HEADER,
    EngineError,
    TrialHandle,
    TrialStatus,
)
from nika.engine_protocol import ATTEMPT_FENCED_HEADER

Reply = tuple[int, bytes]
_HANDLE_OPS = frozenset(
    {
        "begin",
        "agent_endpoints",
        "close_agent_endpoints",
        "schedule_operation",
        "fault_check",
        "score",
    }
)


def _conflict(message: str = "Deployment changed") -> Reply:
    return 409, json.dumps({"error": message, "error_type": "FileExistsError"}).encode()


def _stopped(sid: str) -> Reply:
    return 200, json.dumps({"result": {"session_id": sid, "state": "stopped"}}).encode()


_UNRESOLVED = (502, b'{"error":"Start outcome unresolved"}')
# FileExistsError would make a client discard the original attempt token.
_MISMATCH = (
    409,
    b'{"error":"Engine replied for another deployment","error_type":"EngineError"}',
)


@dataclass
class TrialReservation:
    engine_id: str
    session_id: str
    trial_dir: str
    agent: str | None = None
    draining: bool = False
    settling: bool = False
    attempt: str | None = None
    starting: bool = False
    stopping: int = 0
    in_flight_ops: int = 0
    pending_abort_status: str | None = None
    stopped: bytes | None = None
    dispatch_acked: bool = False
    ambiguous: bool = False
    stop_requested: bool = False
    attempt_fenced: bool = False

    @property
    def busy(self) -> bool:
        return bool(self.starting or self.stopping or self.in_flight_ops)

    def accepts_handle(
        self,
        agent: str | None,
        directory: str | None,
        attempt: str | None,
        *,
        require_attempt: bool = False,
    ) -> bool:
        """Check a handle under the admission lock, including during teardown."""
        if (
            self.draining
            or self.settling
            or self.starting
            or self.stopping
            or self.stopped
            or self.stop_requested
            or self.pending_abort_status
            or self.ambiguous
        ):
            return False
        if self.trial_dir and directory != self.trial_dir:
            return False
        if agent and self.agent and agent != self.agent:
            return False
        if attempt:
            return attempt == self.attempt
        if require_attempt and self.attempt:
            return False
        return bool(agent and agent == self.agent) or not (self.attempt or self.agent)

    def resolve_handle(self, client: EngineClient) -> TrialHandle | None:
        """Preserve failed states, which may still own a deployed handle."""
        if self.agent:
            return TrialHandle(
                session_id=self.session_id,
                trial_dir=self.trial_dir,
                agent_session_id=self.agent,
            )
        query = {"session_id": self.session_id}
        if self.attempt:
            query["attempt"] = self.attempt
        try:
            state = client._status("trial_status", query)
        except (EngineError, FileNotFoundError):
            if not (self.ambiguous and self.attempt and client.attempt_fenced):
                raise
            # A token-aware queue can retire the POST even before delivery.
            self.attempt_fenced = True
            client._await(
                "stop_trial",
                {
                    "handle": {
                        "session_id": self.session_id,
                        "trial_dir": self.trial_dir,
                    },
                    "status": "aborted",
                    "attempt": self.attempt,
                },
                "stopped",
            )
            return None
        verify_status_owner(state, self.session_id)
        if state.state == "deploying":
            state = client._await("trial_status", query, None)
        if self.attempt and client.attempt_fenced is True:
            self.attempt_fenced = True
        if state.state == "stopped":
            return None
        handle = state.handle
        if (
            state.state == "failed"
            and handle is None
            and (self.dispatch_acked or self.attempt_fenced)
        ):
            return None
        if (
            not handle
            or handle.session_id != self.session_id
            or handle.trial_dir != self.trial_dir
        ):
            raise RuntimeError("Deployment owner unresolved")
        return handle


class EngineFence:
    """Admit requests under one lock, then recheck ownership after network I/O."""

    def __init__(
        self,
        upstream_url: str,
        *,
        token: str,
        api_version: int = API_VERSION,
        lock: threading.RLock | None = None,
        reserve: Callable[[bytes], str | None] | None = None,
        settle: Callable[[bytes, TrialReservation], None] | None = None,
        release: Callable[[str, str], None] | None = None,
    ) -> None:
        self.client = EngineClient(upstream_url, token=token, api_version=api_version)
        self._select_version = False
        self._lock = lock or threading.RLock()
        self._reserve = reserve
        self._settle = settle
        self._release = release
        self.trials: dict[str, TrialReservation] = {}
        # Grading follows teardown. Keep only the most recent closed owner,
        # without keeping deployment rights or a staging reservation alive.
        self.graders: dict[str, TrialReservation] = {}
        self.retired: set[tuple[str, str]] = set()
        self.retired_agents: set[tuple[str, str]] = set()
        self.unreserved_stops: set[str] = set()
        # A timed-out mutation can still reach a legacy queue after its caller
        # leaves. Only destroying this container rules out that delivery.
        self._quarantined: set[str] = set()

    @property
    def api_version(self) -> int:
        return self.client.api_version

    def retire(self, generation: TrialReservation) -> None:
        sid = generation.session_id
        with self._lock:
            if self.trials.get(sid) is not generation:
                return
            del self.trials[sid]
            if generation.attempt:
                self.retired.add((sid, generation.attempt))
            if generation.agent:
                self.retired_agents.add((sid, generation.agent))
                if generation.stopped:
                    self.graders[sid] = TrialReservation(
                        generation.engine_id,
                        sid,
                        generation.trial_dir,
                        agent=generation.agent,
                    )

    def _active_generation(self, sid: str, operation: str) -> TrialReservation | None:
        generation = self.trials.get(sid)
        if generation is None and operation == "score":
            return self.graders.get(sid)
        return generation

    def forward(self, path: str, body: bytes, token: str) -> Reply:
        if not hmac.compare_digest(token.encode(), self.client.token.encode()):
            return 401, b'{"error":"invalid engine token"}'
        prefix, _, operation = path.partition("/")
        if not operation.isidentifier():
            return 404, b'{"error":"invalid engine path"}'
        with self._lock:
            if self._select_version:
                for version in engine_protocol.SUPPORTED_API_VERSIONS:
                    if prefix == f"v{version}":
                        self.client.api_version = version
                        self._select_version = False
                        break
            if prefix != f"v{self.api_version}":
                return 404, b'{"error":"unsupported engine API version"}'
        scoped = operation in _HANDLE_OPS
        if not scoped and operation not in (
            "start_trial",
            "stop_trial",
            "trial_status",
        ):
            return self._forward(path, body)[:2]
        try:
            args = json.loads(body)
            payload = args
            if operation == "start_trial":
                payload = args["request"]
            elif scoped or operation == "stop_trial":
                payload = args["handle"]
            sid = payload["session_id"]
            attempt = args.get("attempt")
            agent = payload.get("agent_session_id")
            directory = payload.get("trial_dir")
            if (
                not isinstance(sid, str)
                or not sid
                or any(
                    v is not None and not isinstance(v, str)
                    for v in (agent, attempt, directory)
                )
            ):
                raise ValueError
        except (KeyError, AttributeError, ValueError, TypeError):
            return 400, b'{"error":"Invalid lifecycle request"}'

        start = operation == "start_trial"
        stop = operation == "stop_trial"
        with self._lock:
            generation = self._active_generation(sid, operation)
            if attempt and (sid, attempt) in self.retired:
                if start:
                    return _conflict("Deployment attempt already retired")
                return _conflict() if scoped else _stopped(sid)
            if (stop or operation == "trial_status") and agent:
                if (sid, agent) in self.retired_agents:
                    return _stopped(sid)
                if (
                    operation == "trial_status"
                    and generation
                    and generation.agent
                    and generation.agent != agent
                ):
                    return _conflict("Deployment owner changed")
            if start and sid in self._quarantined:
                return _conflict("Deployment unresolved until engine shutdown")
            if start and sid in self.unreserved_stops:
                return _conflict("Recovery stop in progress")
            if start and generation is None:
                superseded_graders = [
                    grader.session_id
                    for grader in self.graders.values()
                    if grader.session_id == sid or grader.trial_dir == directory
                ]
                if any(self.graders[k].in_flight_ops for k in superseded_graders):
                    return _conflict("Grading in progress")
                if self._reserve:
                    if busy := self._reserve(body):
                        return _conflict(busy)
                    generation = self.trials.get(sid)
                    if generation is None:
                        return _conflict("Invalid staging directory")
                else:
                    generation = self.trials[sid] = TrialReservation(
                        "", sid, directory or ""
                    )
                for grader_sid in superseded_graders:
                    self.graders.pop(grader_sid, None)
                generation.attempt = attempt
                generation.starting = True
            elif attempt and (not generation or generation.attempt != attempt):
                if stop:
                    self.retired.add((sid, attempt))
                    if generation is None:
                        return _stopped(sid)
                return _conflict()
            elif start and generation:
                if (
                    generation.draining
                    or generation.settling
                    or generation.stopping
                    or generation.trial_dir != (directory or "")
                    or generation.attempt != attempt
                ):
                    return _conflict()
                if generation.starting:
                    return _UNRESOLVED
                # Never replay a POST against a restartable legacy slot.
                path = path.rsplit("/", 1)[0] + "/trial_status"
                body = json.dumps({"session_id": sid, "attempt": attempt}).encode()
                operation = "trial_status"
            if scoped:
                if not generation or not generation.accepts_handle(
                    agent, directory, attempt, require_attempt=operation == "begin"
                ):
                    return _conflict()
                generation.in_flight_ops += 1
            if stop:
                if not agent and not attempt:
                    # Failed starts and older engines leave no identity to
                    # resume with. They can only stop an unreserved session.
                    if generation:
                        return _conflict("Missing deployment identity")
                    if any(key[0] == sid for key in self.retired):
                        return _stopped(sid)
                if generation:
                    if not attempt and (generation.starting or generation.ambiguous):
                        return _conflict()
                    if agent and generation.agent and generation.agent != agent:
                        return _conflict("Deployment owner changed")
                    if generation.starting and attempt:
                        generation.pending_abort_status = str(
                            args.get("status") or "finished"
                        )
                    if (
                        generation.starting
                        or generation.settling
                        or generation.in_flight_ops
                    ):
                        return _UNRESOLVED
                    generation.stopping += 1
                else:
                    if sid in self.unreserved_stops:
                        return _conflict("Recovery stop in progress")
                    self.unreserved_stops.add(sid)

        if stop and generation is None:
            return self._recover(path, body, sid, agent)

        try:
            if stop and generation:
                prepared = self._prepare_stop(generation, args, body)
                if isinstance(prepared, tuple):
                    return prepared
                body = prepared
            status, raw, fenced = self._forward(path, body)
            with self._lock:
                current = self._active_generation(sid, operation)
                if current is not generation:
                    if stop or (current is None and not scoped):
                        return _stopped(sid)
                    return _conflict()
                if generation is None:
                    return status, raw
                if fenced and attempt:
                    generation.attempt_fenced = True
                if scoped:
                    if status == 502 and not generation.attempt_fenced:
                        self._quarantined.add(sid)
                    if generation.draining or generation.settling:
                        return _conflict()
                    if operation != "begin":
                        return self._checked_reply(generation, status, raw)
                return self._record(generation, operation, status, raw)
        finally:
            if generation:
                self._finish(generation, operation)

    def _checked_reply(
        self, generation: TrialReservation, status: int, raw: bytes
    ) -> Reply:
        if status == 200:
            try:
                result = json.loads(raw)["result"]
                if isinstance(result, dict) and result.get("handle") is not None:
                    handle = TrialHandle.model_validate(result["handle"])
                    if not self._identify(generation, handle):
                        return _MISMATCH
            except (ValueError, KeyError, TypeError):
                return _UNRESOLVED
        return status, raw

    def _recover(self, path: str, body: bytes, sid: str, agent: str | None) -> Reply:
        """Exclude starts through completion of an ordinary recovery stop."""
        try:
            status, raw, fenced = self._forward(path, body)
            if status == 502 and not fenced:
                with self._lock:
                    self._quarantined.add(sid)
            if status == 200:
                state = TrialStatus.model_validate(json.loads(raw)["result"])
                verify_status_owner(state, sid, agent)
                if state.state == "stopping":
                    poll = {"session_id": sid}
                    if agent:
                        poll["agent_session_id"] = agent
                    state = self.client._await("trial_status", poll, "stopped")
                if state.state == "stopped":
                    if agent:
                        with self._lock:
                            self.retired_agents.add((sid, agent))
                    return _stopped(sid)
            return status, raw
        except DeploymentMismatch:
            return _MISMATCH
        except (EngineError, OSError, ValueError, KeyError, TypeError):
            return 502, b'{"error":"Recovery stop unresolved"}'
        finally:
            with self._lock:
                self.unreserved_stops.discard(sid)

    def _prepare_stop(
        self, generation: TrialReservation, args: dict, body: bytes
    ) -> bytes | Reply:
        """Resolve an unpolled deployment before a legacy stop can select it."""
        if not generation.agent:
            try:
                resolved = generation.resolve_handle(self.client)
            except (RuntimeError, OSError) as exc:
                with self._lock:
                    if generation.ambiguous and not generation.attempt_fenced:
                        self._quarantined.add(generation.session_id)
                return _MISMATCH if isinstance(exc, DeploymentMismatch) else _UNRESOLVED
            agent = args["handle"].get("agent_session_id")
            with self._lock:
                if resolved is None:
                    if generation.ambiguous and not generation.attempt_fenced:
                        self._quarantined.add(generation.session_id)
                        return _UNRESOLVED
                    if agent:
                        return _conflict()
                    result = _stopped(generation.session_id)
                    generation.stopped = result[1]
                    return result
                if agent and agent != resolved.agent_session_id:
                    return _conflict("Deployment owner changed")
                if not self._identify(generation, resolved):
                    return _MISMATCH
                body = json.dumps(
                    {**args, "handle": resolved.model_dump(mode="json")}
                ).encode()
        with self._lock:
            generation.stop_requested = True
        return body

    def _record(
        self, generation: TrialReservation, operation: str, status: int, raw: bytes
    ) -> Reply:
        """Consume only evidence belonging to this reservation, under the lock."""
        sid = generation.session_id
        if operation == "start_trial":
            if 400 <= status < 500:
                if self._release:
                    self._release(sid, generation.trial_dir)
                self.retire(generation)
            else:
                # Even HTTP 200 needs a matching status before it acknowledges this POST.
                generation.ambiguous = True
        elif (
            operation == "stop_trial"
            and status == 502
            and not generation.attempt_fenced
        ):
            self._quarantined.add(sid)
        if status != 200:
            return status, raw
        try:
            state = TrialStatus.model_validate(json.loads(raw)["result"])
        except (ValueError, KeyError, TypeError):
            return _UNRESOLVED
        if state.session_id != sid:
            return _MISMATCH
        if not generation.attempt_fenced:
            # An earlier generation's terminal state says nothing about a POST
            # still in transit. Even its stopped handle may carry an agent ID.
            if state.state == "stopped" and (
                not generation.stop_requested or generation.ambiguous
            ):
                return _UNRESOLVED
            if (
                operation != "start_trial"
                and generation.ambiguous
                and not (
                    state.handle
                    and state.handle.agent_session_id
                    and state.state in ("deploying", "deployed", "preparing", "ready")
                )
            ):
                return _UNRESOLVED
        if state.handle and not self._identify(generation, state.handle):
            return _MISMATCH
        if operation == "start_trial":
            generation.ambiguous = False
            generation.dispatch_acked = True
        if state.state == "stopped":
            generation.stopped = raw
        elif (
            operation == "start_trial" and state.state == "failed" and not state.handle
        ):
            generation.stopped = _stopped(sid)[1]
        return status, raw

    def _finish(self, generation: TrialReservation, operation: str) -> None:
        with self._lock:
            if operation == "start_trial":
                generation.starting = False
            elif operation == "stop_trial":
                generation.stopping -= 1
            elif operation in _HANDLE_OPS:
                generation.in_flight_ops -= 1
            sid = generation.session_id
            if self.trials.get(sid) is not generation or sid in self._quarantined:
                return
            if generation.busy:
                return
            stopped = generation.stopped
            if stopped:
                if self._settle is None:
                    self.retire(generation)
                    return
            elif operation != "start_trial" or not generation.pending_abort_status:
                return
        if stopped:
            # Snapshot outside the admission lock. The host rechecks the generation.
            assert self._settle
            self._settle(stopped, generation)
        else:
            self._drain_abort(generation)

    def _drain_abort(self, generation: TrialReservation) -> None:
        """The cancelling caller may have gone away before dispatch completed."""
        sid = generation.session_id
        payload = {
            "handle": {"session_id": sid, "trial_dir": generation.trial_dir},
            "attempt": generation.attempt,
            "status": generation.pending_abort_status,
        }
        status, raw = self.forward(
            f"v{self.api_version}/stop_trial",
            json.dumps(payload).encode(),
            self.client.token,
        )
        if status != 200 or json.loads(raw)["result"]["state"] != "stopping":
            return
        try:
            state = self.client._await(
                "trial_status",
                {"session_id": sid, "attempt": generation.attempt},
                "stopped",
            )
        except (EngineError, OSError):
            # Retain the reservation for a client retry or lease recovery.
            return
        with self._lock:
            if self.trials.get(sid) is not generation:
                return
            self._record(
                generation,
                "trial_status",
                200,
                json.dumps({"result": state.model_dump(mode="json")}).encode(),
            )
        self._finish(generation, "trial_status")

    def _identify(self, generation: TrialReservation, handle: TrialHandle) -> bool:
        agent = handle.agent_session_id
        if (
            handle.session_id != generation.session_id
            or (generation.trial_dir and handle.trial_dir != generation.trial_dir)
            or (generation.agent and generation.agent != agent)
            or (agent and (generation.session_id, agent) in self.retired_agents)
        ):
            return False
        generation.trial_dir = handle.trial_dir
        if agent:
            generation.agent = agent
            generation.ambiguous = False
        return True

    def _forward(self, path: str, body: bytes | None) -> tuple[int, bytes, bool]:
        request = urllib.request.Request(
            f"{self.client.base_url}/{path}",
            data=body,
            headers={
                "Content-Type": "application/json",
                ENGINE_TOKEN_HEADER: self.client.token,
            },
        )
        # ``agent-ready`` answers when the timeline releases the agent.
        timeout = SETTLE_TIMEOUT_SEC if path.endswith("/schedule_operation") else 600
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return (
                    response.status,
                    response.read(),
                    response.headers.get(ATTEMPT_FENCED_HEADER) == "1",
                )
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers.get(ATTEMPT_FENCED_HEADER) == "1"
        except (OSError, http.client.HTTPException) as exc:
            return (
                502,
                json.dumps({"error": f"benchmark engine unreachable: {exc}"}).encode(),
                False,
            )


class LocalEngineFenceProxy(ThreadingHTTPServer):
    # ThreadingMixIn.server_close joins all non-daemon request threads.
    daemon_threads = False

    def __init__(
        self, upstream_url: str, *, token: str, api_version: int = API_VERSION
    ):
        self.fence = EngineFence(upstream_url, token=token, api_version=api_version)
        self._closing = threading.Event()
        self._lock = threading.Lock()
        self._connections: set[socket.socket] = set()
        super().__init__(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self.server_port}"

    def process_request_thread(self, request, client_address) -> None:
        assert isinstance(request, socket.socket)
        with self._lock:
            if self._closing.is_set():
                self.shutdown_request(request)
                return
            request.settimeout(30)
            self._connections.add(request)
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._lock:
                self._connections.discard(request)

    def close(self) -> None:
        self._closing.set()
        with self._lock:
            for conn in self._connections:
                try:
                    conn.shutdown(socket.SHUT_RD)
                except OSError:
                    pass
        self.shutdown()
        self.server_close()


_MAX_BODY_BYTES = 64 * 1024 * 1024


class _Handler(BaseHTTPRequestHandler):
    @property
    def fence(self) -> EngineFence:
        assert isinstance(self.server, LocalEngineFenceProxy)
        return self.server.fence

    def do_POST(self):
        path = self.path.lstrip("/")
        raw_length = self.headers.get("Content-Length", "0")
        try:
            content_length = int(raw_length)
        except ValueError:
            self.send_error(400, "Invalid Content-Length")
            return
        if content_length < 0:
            self.send_error(400, "Negative Content-Length")
            return
        if content_length > _MAX_BODY_BYTES:
            self.send_error(413, "Request body too large")
            return
        body = self.rfile.read(content_length)
        assert isinstance(self.server, LocalEngineFenceProxy)
        if self.server._closing.is_set():
            self.send_error(503)
            return
        self._reply(
            *self.fence.forward(path, body, self.headers.get(ENGINE_TOKEN_HEADER, ""))
        )

    def do_GET(self):
        if self.path != "/health":
            self.send_error(404)
            return
        self._reply(*self.fence._forward("health", None)[:2])

    def _reply(self, status: int, raw: bytes):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header(ATTEMPT_FENCED_HEADER, "1")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format, *args):
        pass


@contextmanager
def fenced_engine_proxy(
    upstream_url: str, *, token: str, api_version: int | None = None
) -> Iterator[LocalEngineFenceProxy]:
    with LocalEngineFenceProxy(
        upstream_url,
        token=token,
        api_version=API_VERSION if api_version is None else api_version,
    ) as proxy:
        # Container startup precedes manifest selection by the frontend.
        # Bind an unconfigured proxy to its first authenticated request.
        proxy.fence._select_version = api_version is None
        worker = threading.Thread(target=proxy.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield proxy
        finally:
            proxy.close()
            worker.join()
