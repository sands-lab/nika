"""HTTP client for the NIKA Remote lab-host daemon."""

from __future__ import annotations

import http.client
import json
import socket
import urllib.error
import urllib.request
from collections.abc import Collection
from typing import Any, Literal
from urllib.parse import quote, urljoin

from nika.engine_protocol import AgentAccess, require_supported
from nika.remote.config import (
    REMOTE_TOKEN_HEADER,
    RemoteConfig,
    load_remote_config,
)
from nika.remote.protocol import (
    SUPPORTED_REMOTE_API_VERSIONS,
    EngineStartRequest,
    EngineStartResponse,
    EnvStartRequest,
    EnvStartResponse,
    FailureInjectRequest,
    FailureInjectResponse,
    HealthResponse,
    McpAttachRequest,
    McpAttachResponse,
    PolicyMode,
    SessionCloseRequest,
    SessionContainersResponse,
    SessionLogResponse,
    SessionRebindRequest,
    SessionRebindResponse,
    SessionVerifyRequest,
)
from nika.utils.errors import NikaRemoteError


class RemoteError(NikaRemoteError, RuntimeError):
    """Raised when the remote daemon returns an error or is unreachable."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        error_type: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.error_type = error_type


class RemoteTimeoutError(RemoteError):
    """Raised when a request outlasts its timeout."""


class _KeepAlive:
    """Notice a lab host that vanished while a request waits for a long time."""

    sock: socket.socket

    def connect(self) -> None:
        super().connect()  # type: ignore[misc]
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        # macOS names the idle time TCP_KEEPALIVE.
        idle = getattr(socket, "TCP_KEEPIDLE", getattr(socket, "TCP_KEEPALIVE", None))
        for option, value in (
            (idle, 60),
            (getattr(socket, "TCP_KEEPINTVL", None), 15),
            (getattr(socket, "TCP_KEEPCNT", None), 4),
        ):
            if option is not None:
                self.sock.setsockopt(socket.IPPROTO_TCP, option, value)


class _HTTPConnection(_KeepAlive, http.client.HTTPConnection):
    pass


class _HTTPSConnection(_KeepAlive, http.client.HTTPSConnection):
    pass


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_HTTPSConnection, req)


LAB_HOST_OPENER = urllib.request.build_opener(_HTTPHandler, _HTTPSHandler)


class RemoteClient:
    """Synchronous HTTP client for lab-side remote operations."""

    def __init__(self, config: RemoteConfig | None = None) -> None:
        self.config = config or load_remote_config()

    def _headers(
        self, *, content_type: str | None = "application/json"
    ) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.config.token:
            headers[REMOTE_TOKEN_HEADER] = self.config.token
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def _url(self, path: str) -> str:
        return urljoin(self.config.base_url + "/", path.lstrip("/"))

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        timeout: float | None = 600.0,
        expect_json: bool = True,
    ) -> Any:
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self._url(path),
            data=data,
            headers=self._headers(
                content_type="application/json" if body is not None else None
            ),
            method=method,
        )
        try:
            with LAB_HOST_OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read()
                if not expect_json:
                    return raw
                if not raw:
                    return {}
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            error_type: str | None = None
            try:
                payload = json.loads(detail)
                message = payload.get("error") or detail
                raw_type = payload.get("error_type")
                error_type = str(raw_type) if raw_type else None
            except json.JSONDecodeError:
                message = detail or str(exc)
            if exc.code == 401:
                message += (
                    "; set NIKA_REMOTE_TOKEN on this host to the lab host's token "
                    "(its NIKA_REMOTE_TOKEN, or the `remote_token` file in its "
                    "NIKA state folder)"
                )
            raise RemoteError(
                f"Remote {method} {path} failed ({exc.code}): {message}",
                status=exc.code,
                error_type=error_type,
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            # Includes a connection lost after the request was sent.
            reason = getattr(exc, "reason", None) or exc
            error = RemoteTimeoutError if isinstance(exc, TimeoutError) else RemoteError
            raise error(
                f"Cannot reach NIKA remote at {self.config.base_url}: {reason}"
            ) from exc

    def health(self) -> HealthResponse:
        response = HealthResponse.model_validate(
            self._request("GET", "/health", timeout=10.0)
        )
        require_supported(
            "NIKA Remote API", response.api_version, SUPPORTED_REMOTE_API_VERSIONS
        )
        return response

    def schedule_operation(
        self, session_id: str, operation: str, *, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return self._request(
            "GET" if operation == "status" else "POST",
            f"/v1/sessions/{session_id}/schedule/{operation}",
            body=body,
            timeout=10.0 if operation == "status" else None,
        )

    # Deploy + verify and inject + verify block server-side for as long as the
    # scenario's verify budget allows (up to 30 min for large labs), so these
    # calls wait for the server's answer instead of a fixed client timeout.
    def env_start(
        self, request: EnvStartRequest, *, timeout: float | None = None
    ) -> EnvStartResponse:
        return EnvStartResponse.model_validate(
            self._request(
                "POST", "/v1/env/start", body=request.model_dump(), timeout=timeout
            )
        )

    def failure_inject(self, request: FailureInjectRequest) -> FailureInjectResponse:
        return FailureInjectResponse.model_validate(
            self._request(
                "POST", "/v1/failure/inject", body=request.model_dump(), timeout=None
            )
        )

    def fault_artifact(
        self, session_id: str, *, timeout: float = 180.0
    ) -> dict[str, Any]:
        """Bound the recheck wait, including slow Docker reads and their retry."""
        payload = self._request(
            "GET", f"/v1/sessions/{session_id}/fault-artifact", timeout=timeout
        )
        if not isinstance(payload, dict):
            raise RemoteError("Unexpected fault-artifact response shape")
        return payload

    def symptom_baseline(
        self,
        session_id: str,
        *,
        fault: str = "",
        inject: dict[str, Any] | None = None,
        task: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Read a failure's healthy symptom baseline before it is injected."""
        return self._request(
            "POST",
            f"/v1/sessions/{session_id}/symptom/baseline",
            body={"task": task}
            if task is not None
            else {"fault": fault, "inject": inject},
            timeout=600.0,
        )

    def symptom(
        self,
        session_id: str,
        *,
        baseline_session: str,
        timeout: float = 600.0,
    ) -> dict[str, Any]:
        """Check the symptom of the failure a restored case image carries."""
        result = self._request(
            "POST",
            f"/v1/sessions/{session_id}/symptom",
            body={"baseline_session": baseline_session},
            timeout=timeout,
        )
        if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
            raise RemoteError("Unexpected symptom response shape")
        return result

    def mcp_attach(
        self,
        session_id: str,
        *,
        policy_mode: PolicyMode = "two_phase",
        public_host: str | None = None,
        access: AgentAccess | None = None,
        tool_call_limits: dict[Literal["diagnosis", "submission"], int] | None = None,
    ) -> McpAttachResponse:
        body = McpAttachRequest(
            tool_call_limits=tool_call_limits,
            policy_mode=policy_mode,
            public_host=public_host or self.config.host,
            access=access,
        )
        resp = McpAttachResponse.model_validate(
            self._request(
                "POST",
                f"/v1/sessions/{session_id}/mcp/attach",
                body=body.model_dump(),
            )
        )
        # Use the configured host and port the local agent can reach.
        return resp.model_copy(
            update={"gateway_base_url": self.config.gateway_url(resp.gateway_port)}
        )

    def mcp_detach(self, session_id: str) -> None:
        self._request("POST", f"/v1/sessions/{session_id}/mcp/detach", body={})

    def close_session(
        self,
        session_id: str | None = None,
        *,
        undeploy: bool = True,
        stop_all: bool = False,
        agent_session_id: str | None = None,
    ) -> None:
        body = SessionCloseRequest(
            undeploy=undeploy, stop_all=stop_all, agent_session_id=agent_session_id
        ).model_dump(exclude_none=True)
        if stop_all:
            self._request("POST", "/v1/sessions/wipe", body=body)
            return
        if not session_id:
            raise ValueError("session_id is required unless stop_all=True")
        self._request("POST", f"/v1/sessions/{session_id}/close", body=body)

    def rebind_session(
        self,
        session_id: str,
        new_session_id: str,
        *,
        agent_session_id: str | None = None,
        restore_runtime: bool = False,
    ) -> SessionRebindResponse:
        body = SessionRebindRequest(
            session_id=new_session_id,
            agent_session_id=agent_session_id,
            restore_runtime=restore_runtime,
        ).model_dump()
        return SessionRebindResponse.model_validate(
            self._request("POST", f"/v1/sessions/{session_id}/rebind", body=body)
        )

    def verify_session(
        self,
        session_id: str,
        *,
        initial_baseline: bool = False,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/sessions/{session_id}/verify",
            body=SessionVerifyRequest(initial_baseline=initial_baseline).model_dump(),
            timeout=timeout,
        )

    def read_log(self, session_id: str, name: str, offset: int) -> SessionLogResponse:
        return SessionLogResponse.model_validate(
            self._request(
                "GET",
                f"/v1/sessions/{session_id}/logs/{name}?offset={int(offset)}",
                timeout=30.0,
            )
        )

    def get_session(self, session_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/sessions/{session_id}")

    def session_containers(self, session_id: str) -> SessionContainersResponse:
        return SessionContainersResponse.model_validate(
            self._request("GET", f"/v1/sessions/{session_id}/containers")
        )

    def list_sessions(self, *, running_only: bool = True) -> list[dict[str, Any]]:
        q = "running_only=true" if running_only else "running_only=false"
        payload = self._request("GET", f"/v1/sessions?{q}")
        sessions = payload.get("sessions", payload)
        if not isinstance(sessions, list):
            raise RemoteError("Unexpected /v1/sessions response shape")
        return sessions

    def session_artifacts(
        self, session_id: str, *, agent_session_id: str | None = None
    ) -> bytes:
        query = (
            f"?agent_session_id={quote(agent_session_id, safe='')}"
            if agent_session_id
            else ""
        )
        raw = self._request(
            "GET",
            f"/v1/sessions/{session_id}/artifacts{query}",
            expect_json=False,
            timeout=600.0,
        )
        if not isinstance(raw, (bytes, bytearray)):
            raise RemoteError("Artifact response was not binary")
        return bytes(raw)

    # Benchmark engines on the lab host (``/v1/engines``).
    def start_engine(self, request: EngineStartRequest) -> EngineStartResponse:
        # Building the engine image or lab images can take a while.
        return EngineStartResponse.model_validate(
            self._request(
                "POST", "/v1/engines", body=request.model_dump(), timeout=None
            )
        )

    def renew_engine(self, engine_id: str) -> None:
        self._request("POST", f"/v1/engines/{engine_id}/lease", body={}, timeout=30.0)

    def stop_engine(self, engine_id: str) -> None:
        self._request("POST", f"/v1/engines/{engine_id}/stop", body={}, timeout=None)

    def pull_trial_files(
        self,
        engine_id: str,
        trial_dir: str,
        *,
        skip: Collection[str] = (),
        agent_session_id: str | None = None,
        session_id: str | None = None,
    ) -> None:
        """Copy the lab host's files of *trial_dir* into the same local folder."""
        from pathlib import Path

        from nika.remote.artifacts import artifact_owner, publish_archive

        owner = artifact_owner(Path(trial_dir))
        if owner and agent_session_id and owner[1] not in (None, agent_session_id):
            raise ValueError("Trial replaced")
        suffix = (
            f"&agent_session_id={quote(agent_session_id)}" if agent_session_id else ""
        )
        raw = self._request(
            "GET",
            f"/v1/engines/{engine_id}/files?trial_dir={quote(trial_dir)}{suffix}",
            expect_json=False,
            timeout=600.0,
        )
        if not isinstance(raw, (bytes, bytearray)):
            raise RemoteError("Trial files response was not binary")
        publish_archive(
            bytes(raw),
            Path(trial_dir),
            owner,
            skip,
            session_id=session_id,
            agent=agent_session_id,
        )

    def read_trial_log(
        self,
        engine_id: str,
        trial_dir: str,
        name: str,
        offset: int,
        *,
        agent_session_id: str | None = None,
    ) -> SessionLogResponse:
        return SessionLogResponse.model_validate(
            self._request(
                "GET",
                f"/v1/engines/{engine_id}/logs/{name}"
                f"?trial_dir={quote(trial_dir)}&offset={int(offset)}"
                + (
                    f"&agent_session_id={quote(agent_session_id)}"
                    if agent_session_id
                    else ""
                ),
                timeout=30.0,
            )
        )
