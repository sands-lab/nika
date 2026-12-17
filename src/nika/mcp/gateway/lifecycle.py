"""Start and stop the host-side MCP HTTP gateway."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import Any

import uvicorn

from nika.mcp.gateway.access import (
    AgentAccess,
    configured_access,
    policy_snapshot,
    session_node_access,
    session_node_capabilities,
)
from nika.mcp.gateway.app import create_gateway_app, reset_gateway_mcp_state
from nika.mcp.gateway.session_registry import (
    clear_sessions,
    register_session,
    unregister_session,
)
from nika.utils.net import pick_free_port

SANDBOX_GATEWAY_BIND_HOST = "0.0.0.0"
SANDBOX_GATEWAY_AGENT_HOST = "host.docker.internal"

_manager_lock = threading.Lock()
_active_manager: McpGatewayManager | None = None
# Concurrent ``mcp_gateway_for_session`` callers in one process each own a
# manager. FastMCP server objects are process-global, so resetting them while
# a sibling gateway is still live drops in-flight MCP sessions for every
# gateway sharing this process.
_live_managers: set[McpGatewayManager] = set()


@dataclass(eq=False)
class McpGatewayManager:
    host: str
    port: int
    backend: str | None = None
    # Container-reachable URL for sandboxed agents; ``None`` means base_url.
    agent_url: str | None = None
    _server: uvicorn.Server | None = None
    _thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> None:
        # FastMCP servers are process-global: building two gateway apps at
        # once lets both share (and double-run) one session manager.
        with _manager_lock:
            app = create_gateway_app(backend=self.backend)
        config = uvicorn.Config(
            app,
            host=self.host,
            port=self.port,
            log_level="warning",
            # Agents may pause longer than uvicorn's default 5 s
            # between MCP requests. A client that reuses a connection the
            # gateway just closed loses the request (ECONNRESET), so let the
            # client close idle connections instead.
            timeout_keep_alive=300,
            # An idle SSE stream must not keep a finished gateway alive.
            timeout_graceful_shutdown=2,
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._server.run,
            name="nika-mcp-gateway",
            daemon=True,
        )
        self._thread.start()
        self._wait_until_ready()

    def _wait_until_ready(self, timeout_sec: float = 10.0) -> None:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if self._thread is None or not self._thread.is_alive():
                raise RuntimeError(
                    f"MCP gateway exited before startup at {self.host}:{self.port}"
                )
            if self._server is not None and self._server.started:
                try:
                    with socket.create_connection((self.host, self.port), timeout=0.2):
                        return
                except OSError:
                    pass
            time.sleep(0.05)
        raise TimeoutError(
            f"MCP gateway did not become ready at {self.host}:{self.port}"
        )

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None and self._thread.ident is not None:
            self._thread.join(timeout=5.0)
            if self._thread.is_alive():
                raise TimeoutError(
                    f"MCP gateway did not stop at {self.host}:{self.port}"
                )
        self._server = None
        self._thread = None


def start_gateway(
    *,
    host: str | None = None,
    port: int | None = None,
    backend: str | None = None,
) -> McpGatewayManager:
    """Start the MCP gateway and return its manager."""
    global _active_manager
    if host is None or port is None:
        try:
            from nika.run_config.loader import get_run_config

            mcp = get_run_config().nika.mcp
            if host is None:
                host = mcp.gateway_host
            if port is None:
                port = int(mcp.gateway_port)
        except Exception:  # noqa: BLE001
            if host is None:
                host = "127.0.0.1"
            if port is None:
                port = 0
    bind_host = host
    bind_port = pick_free_port(bind_host) if int(port) == 0 else int(port)

    manager = McpGatewayManager(host=bind_host, port=bind_port, backend=backend)
    with _manager_lock:
        _live_managers.add(manager)
    try:
        manager.start()
    except BaseException:
        _shutdown_manager(manager)
        raise
    with _manager_lock:
        _active_manager = manager
    return manager


def stop_gateway() -> None:
    """Stop the active MCP gateway if running."""
    with _manager_lock:
        manager = _active_manager
    _shutdown_manager(manager, clear_registry=True)


def _shutdown_manager(
    manager: McpGatewayManager | None,
    *,
    clear_registry: bool = False,
) -> None:
    """Stop *manager* without clobbering a sibling gateway in this process."""
    global _active_manager
    if manager is not None:
        manager.stop()
    with _manager_lock:
        if manager is not None:
            _live_managers.discard(manager)
            if _active_manager is manager:
                _active_manager = None
        if _live_managers:
            if _active_manager is None:
                _active_manager = next(iter(_live_managers))
            return
        if manager is not None:
            reset_gateway_mcp_state(backend=manager.backend)
        elif clear_registry:
            reset_gateway_mcp_state()
        if clear_registry:
            clear_sessions()


@contextmanager
def mcp_gateway_for_session(
    session_id: str,
    *,
    scenario_name: str = "",
    policy_mode: str = "two_phase",
    host: str | None = None,
    port: int | None = None,
    sandbox: bool = False,
    sandbox_agent_host: str = SANDBOX_GATEWAY_AGENT_HOST,
    backend: str | None = None,
    access: AgentAccess | None = None,
    tool_call_limits: dict[str, int] | None = None,
) -> Iterator[McpGatewayManager]:
    """Start and register a session gateway, then release its resources.

    *access* is the diagnosis access policy the gateway enforces; without it,
    the run config's ``agent.access.role`` selects one. Only the ``two_phase``
    policy mode exists; other values are rejected.
    """
    if policy_mode != "two_phase":
        raise ValueError(f"unsupported MCP gateway policy_mode: {policy_mode!r}")
    bind_host = host
    if sandbox and bind_host is None:
        bind_host = SANDBOX_GATEWAY_BIND_HOST
    from nika.runtime.factory import resolve_backend
    from nika.utils.session_store import SessionStore

    row = SessionStore().get_session(session_id)
    # Mount the servers of the backend the session deployed, which
    # load_session_mcp_config lists, even for scenarios that run on either.
    resolved_backend = backend or resolve_backend(row)
    manager = start_gateway(host=bind_host, port=port, backend=resolved_backend)
    registered = False
    try:
        if sandbox:
            manager.agent_url = f"http://{sandbox_agent_host}:{manager.port}"
        from nika.run_config.loader import get_run_config

        access = access or configured_access()
        node_roles, collector_nodes, native_cli_nodes = session_node_access(row)
        node_capabilities = session_node_capabilities(row)
        snapshot = policy_snapshot(
            role=access.role, policy=access.policy, node_roles=node_roles
        )
        session_dir = str(row["session_dir"])
        if tool_call_limits is None:
            tool_call_limits = {
                phase: count
                for phase, count in get_run_config().agent.tool_call_limits.items()
            }
        register_session(
            session_id,
            agent_session_id=row.get("agent_session_id") or "",
            scenario_name=scenario_name,
            session_dir=session_dir,
            gateway_url=manager.base_url,
            access_policy=snapshot["diagnosis"],
            tool_call_limits=tool_call_limits,
            node_roles=node_roles,
            node_capabilities=node_capabilities,
            collector_nodes=collector_nodes,
            native_cli_nodes=native_cli_nodes,
            diagnosis_servers=session_diagnosis_servers(
                row, scenario_name=scenario_name, backend=resolved_backend
            ),
        )
        registered = True
        yield manager
    finally:
        try:
            if registered:
                unregister_session(session_id)
        finally:
            _shutdown_manager(manager)


class GatewayLeases:
    """Open MCP gateways of a process that serves several trials, by session id."""

    def __init__(self) -> None:
        self._open: dict[str, ExitStack] = {}
        self._lock = threading.Lock()
        self._session_locks: dict[str, threading.Lock] = {}
        self._session_lock_refs: dict[str, int] = {}

    @contextmanager
    def _session_guard(self, session_id: str) -> Iterator[None]:
        with self._lock:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[session_id] = lock
            self._session_lock_refs[session_id] = (
                self._session_lock_refs.get(session_id, 0) + 1
            )
        lock.acquire()
        try:
            yield
        finally:
            lock.release()
            with self._lock:
                remaining = self._session_lock_refs.get(session_id, 1) - 1
                if remaining <= 0:
                    self._session_lock_refs.pop(session_id, None)
                    if session_id not in self._open:
                        self._session_locks.pop(session_id, None)
                else:
                    self._session_lock_refs[session_id] = remaining

    def open(self, session_id: str, **kwargs: Any) -> McpGatewayManager:
        """Open *session_id*'s gateway, replacing one already open.

        *kwargs* go to :func:`mcp_gateway_for_session`. Operations for the same
        ``session_id`` are serialized while distinct sessions run in parallel.
        """
        with self._session_guard(session_id):
            with self._lock:
                previous = self._open.pop(session_id, None)
            if previous is not None:
                previous.close()
            stack = ExitStack()
            try:
                manager = stack.enter_context(
                    mcp_gateway_for_session(session_id, **kwargs)
                )
                with self._lock:
                    self._open[session_id] = stack
            except BaseException:
                stack.close()
                raise
            return manager

    def close(self, session_id: str) -> bool:
        """Close *session_id*'s gateway; ``False`` if none was open."""
        with self._session_guard(session_id):
            with self._lock:
                stack = self._open.pop(session_id, None)
            if stack is None:
                return False
            stack.close()
            return True

    def __contains__(self, session_id: object) -> bool:
        with self._lock:
            return session_id in self._open

    def __iter__(self) -> Iterator[str]:
        with self._lock:
            return iter(list(self._open))


def session_diagnosis_servers(
    row: Mapping[str, Any],
    *,
    scenario_name: str,
    backend: str | None,
    allow_all_when_empty: bool = True,
) -> list[str] | None:
    """Diagnosis MCP servers of a session (``None``: every mounted server)."""
    from nika.mcp.registry import select_diagnosis_servers
    from nika.runtime.meta import device_profile_for
    from nika.telemetry import telemetry_for_session

    if not scenario_name and allow_all_when_empty:
        return None
    return select_diagnosis_servers(
        scenario_name,
        backend=backend,
        telemetry=telemetry_for_session(row),
        device_profile=device_profile_for(row),
    )


def session_mcp_servers(
    row: Mapping[str, Any],
    *,
    scenario_name: str | None = None,
    backend: str | None = None,
    include_submission: bool = True,
) -> list[str]:
    """Return the concrete MCP server list advertised for a session."""
    from nika.mcp.registry import SUBMISSION_SERVER

    scenario = (
        str(row.get("scenario_name") or "") if scenario_name is None else scenario_name
    )
    servers = list(
        session_diagnosis_servers(
            row,
            scenario_name=scenario,
            backend=backend,
            allow_all_when_empty=False,
        )
        or ()
    )
    if include_submission and SUBMISSION_SERVER not in servers:
        servers.append(SUBMISSION_SERVER)
    return servers
