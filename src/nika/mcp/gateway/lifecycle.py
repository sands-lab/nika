"""Start and stop the host-side MCP HTTP gateway."""

from __future__ import annotations

import os
import socket
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import Any, Iterator

import uvicorn

from nika.mcp.gateway.app import create_gateway_app, reset_gateway_mcp_state
from nika.mcp.gateway.access import (
    AgentAccess,
    configured_access,
    policy_snapshot,
    session_node_access,
)
from nika.mcp.gateway.session_registry import (
    clear_sessions,
    register_session,
    unregister_session,
)
from nika.utils.net import pick_free_port

ENV_GATEWAY_URL = "NIKA_MCP_GATEWAY_URL"
ENV_GATEWAY_AGENT_URL = "NIKA_MCP_GATEWAY_AGENT_URL"
# Host-only phase-advance secret for remote gateways; never exported to sandboxes.
ENV_GATEWAY_PHASE_TOKEN = "NIKA_MCP_GATEWAY_PHASE_TOKEN"

SANDBOX_GATEWAY_BIND_HOST = "0.0.0.0"
SANDBOX_GATEWAY_AGENT_HOST = "host.docker.internal"

_manager_lock = threading.Lock()
_active_manager: "McpGatewayManager | None" = None
# Concurrent ``mcp_gateway_for_session`` callers in one process each own a
# manager. FastMCP server objects are process-global, so resetting them while
# a sibling gateway is still live drops in-flight MCP sessions for every
# gateway sharing this process.
_live_managers: set["McpGatewayManager"] = set()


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
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            if self._thread.is_alive():
                raise TimeoutError(
                    f"MCP gateway did not stop at {self.host}:{self.port}"
                )
        self._server = None
        self._thread = None


def set_gateway_agent_url(manager: McpGatewayManager, *, agent_host: str) -> str:
    """Record the container-reachable gateway URL on *manager*.

    The URL is also exported as ``NIKA_MCP_GATEWAY_AGENT_URL`` because the
    agent-side MCP client (``agent.utils.mcp_client``) reads it from the
    environment. That variable is process global, so NIKA code must read
    ``manager.agent_url`` instead.
    """
    agent_url = f"http://{agent_host}:{manager.port}"
    manager.agent_url = agent_url
    os.environ[ENV_GATEWAY_AGENT_URL] = agent_url
    return agent_url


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
    os.environ[ENV_GATEWAY_URL] = manager.base_url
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
    if manager is None:
        with _manager_lock:
            others_live = bool(_live_managers)
        if clear_registry and not others_live:
            with _manager_lock:
                reset_gateway_mcp_state()
            os.environ.pop(ENV_GATEWAY_URL, None)
            os.environ.pop(ENV_GATEWAY_AGENT_URL, None)
            clear_sessions()
        return

    # Keep the manager registered if its service could not be stopped.
    manager.stop()
    with _manager_lock:
        _live_managers.discard(manager)
        if _active_manager is manager:
            _active_manager = None
        others_live = bool(_live_managers)
        # Prefer a still-live sibling as the process "active" gateway.
        if _active_manager is None and _live_managers:
            _active_manager = next(iter(_live_managers))

    if os.environ.get(ENV_GATEWAY_URL) == manager.base_url:
        os.environ.pop(ENV_GATEWAY_URL, None)
        os.environ.pop(ENV_GATEWAY_AGENT_URL, None)
        # Restore env to a sibling gateway URL when one remains.
        with _manager_lock:
            sibling = _active_manager
        if sibling is not None:
            os.environ[ENV_GATEWAY_URL] = sibling.base_url
            prior_agent = os.environ.get(ENV_GATEWAY_AGENT_URL, "").strip()
            # Keep a container-reachable agent URL when sandboxes are in use.
            if sibling.agent_url:
                os.environ[ENV_GATEWAY_AGENT_URL] = sibling.agent_url
            elif prior_agent or sibling.host in {"0.0.0.0", "::"}:
                os.environ[ENV_GATEWAY_AGENT_URL] = (
                    f"http://{SANDBOX_GATEWAY_AGENT_HOST}:{sibling.port}"
                )

    # Shared FastMCP objects must stay intact while another gateway is live.
    if not others_live:
        with _manager_lock:
            reset_gateway_mcp_state(backend=manager.backend)
        if clear_registry:
            clear_sessions()


def resolve_session_backend(scenario_name: str) -> str | None:
    if not scenario_name:
        return None
    try:
        from nika.net_env.isp.profiles import DEFAULT_BACKEND_FOR_ISP
        from nika.net_env.net_env_pool import resolve_scenario_backend

        return resolve_scenario_backend(
            scenario_name, default_when_ambiguous=DEFAULT_BACKEND_FOR_ISP
        )
    except ValueError:
        return None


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
    """Start gateway, register *session_id*, expose URL via env, then clean up.

    *access* is the diagnosis access policy the gateway enforces; without it,
    the run config's ``agent.access.role`` selects one. Only the ``two_phase``
    policy mode exists; other values are rejected.
    """
    if policy_mode != "two_phase":
        raise ValueError(f"unsupported MCP gateway policy_mode: {policy_mode!r}")
    bind_host = host
    if sandbox and bind_host is None:
        bind_host = SANDBOX_GATEWAY_BIND_HOST
    resolved_backend = backend or resolve_session_backend(scenario_name)
    manager = start_gateway(host=bind_host, port=port, backend=resolved_backend)
    registered = False
    try:
        if sandbox:
            set_gateway_agent_url(manager, agent_host=sandbox_agent_host)
        from nika.utils.session_store import SessionStore

        from nika.run_config.loader import get_run_config

        access = access or configured_access()
        row = SessionStore().get_session(session_id)
        node_roles, collector_nodes, native_cli_nodes = session_node_access(row)
        snapshot = policy_snapshot(
            role=access.role, policy=access.policy, node_roles=node_roles
        )
        session_dir = str(row["session_dir"])
        agent_session_id = str(row.get("agent_session_id") or "").strip() or None
        register_session(
            session_id,
            agent_session_id=agent_session_id,
            scenario_name=scenario_name,
            session_dir=session_dir,
            access_policy=snapshot["diagnosis"],
            tool_call_limits=(
                get_run_config().agent.tool_call_limits
                if tool_call_limits is None
                else tool_call_limits
            ),
            node_roles=node_roles,
            collector_nodes=collector_nodes,
            native_cli_nodes=native_cli_nodes,
            diagnosis_servers=session_diagnosis_servers(
                row, scenario_name=scenario_name, backend=resolved_backend
            ),
        )
        registered = True
        yield manager
    finally:
        if registered:
            unregister_session(session_id)
        _shutdown_manager(manager)


class GatewayLeases:
    """Open MCP gateways of a process that serves several trials, by session id."""

    def __init__(self) -> None:
        self._open: dict[str, ExitStack] = {}
        self._lock = threading.Lock()

    def open(self, session_id: str, **kwargs: Any) -> McpGatewayManager:
        """Open *session_id*'s gateway, replacing one already open.

        *kwargs* go to :func:`mcp_gateway_for_session`.
        """
        self.close(session_id)
        stack = ExitStack()
        manager = stack.enter_context(mcp_gateway_for_session(session_id, **kwargs))
        with self._lock:
            self._open[session_id] = stack
        return manager

    def close(self, session_id: str) -> bool:
        """Close *session_id*'s gateway; ``False`` if none was open."""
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
    row: dict, *, scenario_name: str, backend: str | None
) -> list[str] | None:
    """Diagnosis MCP servers of a session (``None``: every mounted server)."""
    from nika.mcp.registry import select_diagnosis_servers
    from nika.runtime.meta import device_profile_for
    from nika.telemetry import telemetry_for_session

    if not scenario_name:
        return None
    return select_diagnosis_servers(
        scenario_name,
        backend=backend,
        telemetry=telemetry_for_session(row),
        device_profile=device_profile_for(row),
        benchmark_version=row.get("benchmark_version"),
    )
