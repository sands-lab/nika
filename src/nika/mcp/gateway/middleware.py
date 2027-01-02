"""ASGI middleware for session binding, phase gating, and tool-output bounds."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Callable

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS
from starlette.datastructures import Headers

from agent.protocols import DIAGNOSIS
from agent.runtime.contract import SESSION_HEADER, SESSION_TOKEN_HEADER
from nika.mcp.gateway.access import decide_diagnosis_access
from nika.mcp.gateway.context import bind_session, reset_session
from nika.mcp.gateway.policy import is_server_allowed
from nika.mcp.gateway.session_registry import (
    access_token_matches,
    bind_transport_session,
    get_session,
    reserve_tool_call,
    transport_session_matches,
)
from nika.mcp.gateway.tool_log import record_tool_call, tool_result
from nika.mcp.tool_output import (
    MAX_CHARS,
    rewrite_http_body,
)
from nika.utils.fastmcp_settings import ensure_fastmcp_settings_ready

_MCP_JSON = "application/json"

ensure_fastmcp_settings_ready()
_empty_mcp = FastMCP("phase_blocked")


class PhaseGateMiddleware:
    """Bind session context and enforce phase policy for one MCP server mount."""

    def __init__(self, app, *, server_name: str, blocked_app):
        self.app = app
        self.blocked_app = blocked_app
        self.server_name = server_name
        self._streams = {}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Match FastMCP's choice of the first value for repeated HTTP headers.
        headers = Headers(
            raw=[(name.lower(), value) for name, value in scope.get("headers", [])]
        )
        session_id = headers.get(SESSION_HEADER, "").strip()

        if not session_id:
            await _send_json(
                send,
                status=400,
                payload={
                    "jsonrpc": "2.0",
                    "error": {
                        "code": -32000,
                        "message": f"Missing {SESSION_HEADER} header.",
                    },
                    "id": None,
                },
            )
            return

        entry = get_session(session_id)
        if entry is None or entry.agent_session_id != session_id:
            # An unregistered (mistyped or closed) session must fail loudly:
            # the phase-blocked app would answer with an empty tool list,
            # which reads as "this lab has no tools". 403 rather than 404,
            # which Streamable HTTP clients treat as "re-initialize".
            await _send_json(
                send,
                status=403,
                payload={
                    "jsonrpc": "2.0",
                    "error": {
                        "code": -32003,
                        "message": (
                            f"Unknown {SESSION_HEADER}: no running session "
                            "is registered with this gateway."
                        ),
                    },
                    "id": None,
                },
            )
            return

        presented = headers.get(SESSION_TOKEN_HEADER, "").strip()
        if not access_token_matches(session_id, presented):
            await _send_json(
                send,
                status=401,
                payload={
                    "jsonrpc": "2.0",
                    "error": {
                        "code": -32001,
                        "message": f"Missing or invalid {SESSION_TOKEN_HEADER} header.",
                    },
                    "id": None,
                },
            )
            return

        transport_id = headers.get("mcp-session-id", "").strip()
        if transport_id and not transport_session_matches(transport_id, session_id):
            await _send_json(
                send,
                status=403,
                payload={
                    "jsonrpc": "2.0",
                    "error": {
                        "code": -32003,
                        "message": (
                            f"{SESSION_HEADER} does not match the session that "
                            "initialized this MCP connection."
                        ),
                    },
                    "id": None,
                },
            )
            return
        if not transport_id:
            send = _TransportBindingSend(send, session_id)

        # Streamable HTTP clients keep a GET SSE request open while issuing
        # JSON-RPC POSTs.  It has no call body to authorize; consuming it here
        # would wait forever and prevent tools/list from completing.
        if scope.get("method") != "POST":
            target_app = (
                self.app
                if is_server_allowed(session_id, self.server_name)
                else self.blocked_app
            )
            token = bind_session(session_id)
            try:
                await self._handle_transport(
                    target_app, transport_id, headers, scope, receive, send
                )
            finally:
                reset_session(token)
            return

        body = await _read_body(receive)
        # Re-read session state after waiting for the body so a phase advance
        # or unregister that occurred mid-request takes effect before dispatch.
        entry = get_session(session_id)
        if (
            entry is None
            or entry.agent_session_id != session_id
            or not access_token_matches(session_id, presented)
        ):
            await _send_json(
                send,
                status=403,
                payload={
                    "jsonrpc": "2.0",
                    "error": {
                        "code": -32003,
                        "message": (
                            f"Unknown {SESSION_HEADER}: no running session "
                            "is registered with this gateway."
                        ),
                    },
                    "id": None,
                },
            )
            return
        # Refuse what cannot be checked. FastMCP also decodes UTF-16 and UTF-32,
        # so forwarding an unreadable body would skip the policy and the log.
        try:
            message = _parse_message(body)
        except ValueError as exc:
            await _send_json(
                send,
                status=400,
                payload={
                    "jsonrpc": "2.0",
                    "error": {"code": -32600, "message": str(exc)},
                    "id": None,
                },
            )
            return
        call_phase = entry.phase
        server_allowed = is_server_allowed(session_id, self.server_name)
        target_app = self.app if server_allowed else self.blocked_app
        method = message.get("method")
        tool_name, arguments = "", {}
        if method == "tools/call":
            tool_name, arguments = _tool_call(message)
            hint = ""
            if call_phase != DIAGNOSIS:
                allowed = (
                    self.server_name == "task_mcp_server" and tool_name == "submit"
                )
                reason = "" if allowed else "submission_network_access_denied"
            elif not server_allowed:
                allowed, reason = False, "diagnosis_server_not_allowed"
            else:
                decision = decide_diagnosis_access(
                    policy=entry.access_policy,
                    tool_name=tool_name,
                    arguments=arguments,
                    node_roles=entry.node_roles,
                    collector_nodes=entry.collector_nodes,
                    native_cli_nodes=entry.native_cli_nodes,
                    node_capabilities=entry.node_capabilities,
                )
                allowed, reason = decision.allowed, decision.reason
                hint = decision.hint
            if allowed:
                reservation = reserve_tool_call(session_id, expected_phase=call_phase)
                if not reservation.allowed:
                    if reservation.reason == "session_not_registered":
                        await _send_json(
                            send,
                            status=403,
                            payload={
                                "jsonrpc": "2.0",
                                "error": {
                                    "code": -32003,
                                    "message": (
                                        f"Unknown {SESSION_HEADER}: no running session "
                                        "is registered with this gateway."
                                    ),
                                },
                                "id": None,
                            },
                        )
                        return
                    allowed = False
                    if reservation.reason == "phase_changed":
                        current = get_session(session_id)
                        if current is not None:
                            call_phase = current.phase
                        reason = "submission_network_access_denied"
                    else:
                        reason = reservation.reason
            if not allowed:
                detail = f"{reason}. {hint}" if hint else reason
                record_tool_call(
                    entry.session_dir,
                    phase=call_phase,
                    server=self.server_name,
                    tool=tool_name,
                    arguments=arguments,
                    is_error=True,
                    output=f"Access denied: {detail}",
                    denied=reason,
                )
                await _tool_denied(send, message.get("id"), detail)
                return

        rewrite = method in {"tools/call", "tools/list"}
        on_result = None
        if method == "tools/call":
            # The phase the call started in, even if it ends after the switch.
            call_id, call_started = uuid.uuid4().hex, time.monotonic()

            def record_result(
                result_body: bytes, content_type: str, raw_body: bytes
            ) -> None:
                is_error, output = tool_result(result_body, content_type)
                record_tool_call(
                    entry.session_dir,
                    phase=call_phase,
                    server=self.server_name,
                    tool=tool_name,
                    arguments=arguments,
                    is_error=is_error,
                    output=output,
                    call_id=call_id,
                    elapsed_ms=round((time.monotonic() - call_started) * 1000, 1),
                    raw_output=raw_body.decode("utf-8", errors="replace"),
                )

            on_result = record_result

        outbound = (
            _RewritingSend(
                send, bound_call=(method == "tools/call"), on_result=on_result
            )
            if rewrite
            else send
        )

        token = bind_session(session_id)
        try:
            await target_app(scope, _replay_body(body), outbound)
        finally:
            reset_session(token)

    async def _handle_transport(self, app, transport_id, headers, scope, receive, send):
        # The MCP client sends DELETE with its notification GET still open.
        # Finish the GET first so FastMCP never closes a live reader underneath it.
        key = (
            app,
            transport_id,
            scope["path"],
            headers.get("host"),
            headers.get("origin"),
        )
        if scope["method"] == "DELETE" and key in self._streams:
            version = headers.get("mcp-protocol-version")
            if version is None or version in SUPPORTED_PROTOCOL_VERSIONS:
                cancel, ready, done = self._streams[key]
                await ready.wait()
                if not done.is_set():
                    cancel.cancel()
                await done.wait()
        if scope["method"] != "GET" or not transport_id or key in self._streams:
            return await app(scope, receive, send)

        ready, done = anyio.Event(), anyio.Event()
        with anyio.CancelScope() as cancel:
            self._streams[key] = (cancel, ready, done)

            async def track(message):
                if (
                    message["type"] == "http.response.start"
                    and message["status"] == 200
                ):
                    ready.set()
                await send(message)

            try:
                await app(scope, receive, track)
            finally:
                del self._streams[key]
                done.set()
                ready.set()
        if cancel.cancelled_caught:
            await send({"type": "http.response.body", "body": b""})


class _TransportBindingSend:
    """Record the MCP transport session id issued to *session_id*."""

    def __init__(self, send, session_id: str):
        self._send = send
        self._session_id = session_id

    async def __call__(self, message):
        if message["type"] == "http.response.start":
            transport_id = _header_value(
                list(message.get("headers") or []), b"mcp-session-id"
            ).strip()
            if transport_id:
                bind_transport_session(transport_id, self._session_id)
        await self._send(message)


class _RewritingSend:
    """Buffer one HTTP response and rewrite MCP tool list/call payloads."""

    def __init__(
        self,
        send,
        *,
        bound_call: bool,
        on_result: Callable[[bytes, str, bytes], None] | None = None,
    ):
        self._send = send
        self._bound_call = bound_call
        # Called with the rewritten body: what the agent receives.
        self._on_result = on_result
        self._status = 200
        self._headers: list[tuple[bytes, bytes]] = []
        self._chunks: list[bytes] = []

    async def __call__(self, message):
        if message["type"] == "http.response.start":
            self._status = int(message.get("status") or 200)
            self._headers = list(message.get("headers") or [])
            return
        if message["type"] != "http.response.body":
            await self._send(message)
            return
        self._chunks.append(message.get("body") or b"")
        if message.get("more_body"):
            return

        body = b"".join(self._chunks)
        content_type = _header_value(self._headers, b"content-type") or _MCP_JSON
        new_body = rewrite_http_body(
            body,
            content_type=content_type,
            max_chars=MAX_CHARS,
            bound_call=self._bound_call,
        )
        headers = [
            (name, value)
            for name, value in self._headers
            if name.lower() not in {b"content-length", b"transfer-encoding"}
        ]
        headers.append((b"content-length", str(len(new_body)).encode()))
        if self._on_result is not None:
            self._on_result(new_body, content_type, body)
        await self._send(
            {
                "type": "http.response.start",
                "status": self._status,
                "headers": headers,
            }
        )
        await self._send({"type": "http.response.body", "body": new_body})


def _header_value(headers: list[tuple[bytes, bytes]], name: bytes) -> str:
    needle = name.lower()
    for key, value in headers:
        if key.lower() == needle:
            return value.decode("latin-1")
    return ""


async def _send_json(send, *, status: int, payload: dict) -> None:
    body = json.dumps(payload).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", _MCP_JSON.encode()),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _read_body(receive) -> bytes:
    chunks: list[bytes] = []
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return b"".join(chunks)
        chunks.append(message.get("body", b""))
        if not message.get("more_body", False):
            return b"".join(chunks)


def _replay_body(body: bytes):
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            # The inner Streamable HTTP app concurrently watches for a real
            # disconnect.  Do not fabricate one immediately after replaying a
            # POST body: FastMCP treats it as cancellation of initialization.
            await asyncio.Event().wait()
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


def _parse_message(body: bytes) -> dict:
    """Return the one UTF-8 JSON-RPC message of an MCP POST body."""
    try:
        message = json.loads(body.decode("utf-8"))
    except ValueError as exc:
        raise ValueError("The request body must be UTF-8 JSON.") from exc
    if not isinstance(message, dict) or not isinstance(message.get("method", ""), str):
        raise ValueError("The request body must be one JSON-RPC message.")
    if message.get("method") == "tools/call":
        params = message.get("params")
        if (
            not isinstance(params, dict)
            or not isinstance(params.get("name"), str)
            or not isinstance(params.get("arguments"), dict | None)
        ):
            raise ValueError("tools/call needs a tool name and an arguments object.")
    return message


def _tool_call(message: dict) -> tuple[str, dict]:
    params = message["params"]
    return params["name"], dict(params.get("arguments") or {})


async def _tool_denied(send, request_id: object, reason: str) -> None:
    await _send_json(
        send,
        # MCP application errors are JSON-RPC responses, not HTTP transport
        # failures.  Keeping HTTP 200 lets all supported MCP adapters surface
        # the denial to the agent instead of retrying the stream connection.
        status=200,
        payload={
            "jsonrpc": "2.0",
            "error": {"code": -32003, "message": f"Access denied: {reason}"},
            "id": request_id,
        },
    )
