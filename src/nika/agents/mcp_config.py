"""Host-side MCP client config of a session and the submission phase advance.

Agents never build this config: the host writes the session's MCP servers into
the task (see :mod:`nika.agents.sandbox.mcp_manifest`) and agents read it with
:func:`agent.utils.mcp_client.session_mcp_config`.
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from agent.protocols import SUBMISSION
from agent.runtime.contract import (
    SESSION_HEADER,
    SESSION_TOKEN_HEADER,
    SubmissionContext,
    filter_phase_servers,
)
from nika.agents.sandbox.config import SANDBOX_GATEWAY_HOST_BRIDGE
from nika.engine_protocol import AgentEndpoints, GatewayRequest, TrialHandle
from nika.mcp.registry import select_diagnosis_servers
from nika.runtime.meta import device_profile_for
from nika.telemetry import telemetry_for_session
from nika.utils.agent_session_id import resolve_agent_session_id

__all__ = [
    "MCPServerConfig",
    "SESSION_HEADER",
    "SESSION_TOKEN_HEADER",
    "agent_facing_mcp_session_id",
    "agent_http_headers",
    "begin_submission_mcp_phase",
    "engine_gateway",
    "load_session_mcp_config",
    "select_session_servers",
    "session_http_headers",
]

# One gateway per execution context. Never export trial credentials to child processes.
_trial_gateway: ContextVar[tuple[str, str, AgentEndpoints] | None] = ContextVar(
    "trial_gateway", default=None
)


def agent_facing_mcp_session_id(session_id: str) -> str:
    """Resolve the agent handle of an active gateway or stored session."""
    from nika.mcp.gateway.session_registry import get_session
    from nika.utils.session_store import SessionStore

    sid = session_id.strip()
    active = _trial_gateway.get()
    if active is not None:
        _gateway_for(sid)
        return active[1]
    entry = get_session(sid)
    if entry is not None:
        return entry.agent_session_id
    try:
        row = SessionStore().get_session(sid)
    except FileNotFoundError:
        row = None
    return resolve_agent_session_id(row, session_id=sid)


@contextmanager
def engine_gateway(
    session_id: str,
    session_dir: str | Path,
    request: GatewayRequest,
    agent_session_id: str | None = None,
    trial_handle: TrialHandle | None = None,
) -> Iterator[AgentEndpoints]:
    """Bind the engine response to this trial until its gateway closes."""
    from nika.benchmark_engine import benchmark_engine

    engine = benchmark_engine()
    # A remote trial has no local session record. Use the engine's opaque ID.
    agent_id = (
        resolve_agent_session_id(
            session_id=session_id, agent_session_id=agent_session_id
        )
        if agent_session_id is not None
        else agent_facing_mcp_session_id(session_id)
    )
    handle_agent_id = (
        agent_id
        if agent_session_id is not None or agent_id != session_id.strip()
        else None
    )
    handle = trial_handle or TrialHandle(
        session_id=session_id,
        agent_session_id=handle_agent_id,
        trial_dir=str(session_dir),
    )
    endpoints = engine.agent_endpoints(handle, request)
    token = _trial_gateway.set((session_id, agent_id, endpoints))
    try:
        yield endpoints
    finally:
        _trial_gateway.reset(token)
        engine.close_agent_endpoints(handle)


def _gateway_for(session_id: str | None = None) -> AgentEndpoints | None:
    active = _trial_gateway.get()
    if active is None:
        return None
    host_id, agent_id, endpoints = active
    if session_id is not None and session_id not in (host_id, agent_id):
        raise ValueError("The requested session does not own the active gateway.")
    return endpoints


def select_session_servers(
    scenario_name: str,
    *,
    session_id: str | None = None,
    deployment: dict | None = None,
    backend: str | None = None,
    telemetry: Iterable[str] | None = None,
    device_profile: str | None = None,
) -> list[str]:
    """Use the active engine's catalog before interpreting local deployment metadata."""
    from agent.runtime.contract import SUBMISSION_SERVER
    from nika.runtime.factory import resolve_backend
    from nika.utils.session_store import SessionStore

    gateway = _gateway_for(session_id)
    if gateway is not None:
        return list(gateway.servers)
    if deployment is None and session_id is not None:
        try:
            deployment = SessionStore().get_session(session_id)
        except OSError:
            pass
    if deployment is not None:
        backend = backend or resolve_backend(deployment)
        if telemetry is None:
            telemetry = telemetry_for_session(deployment)
        if device_profile is None:
            device_profile = device_profile_for(deployment)
    servers = select_diagnosis_servers(
        scenario_name,
        backend=backend,
        telemetry=telemetry or (),
        device_profile=device_profile,
    )
    if SUBMISSION_SERVER not in servers:
        servers.append(SUBMISSION_SERVER)
    return servers


def session_http_headers(session_id: str) -> dict[str, str]:
    """Build MCP headers for a host client using the agent handle."""
    return agent_http_headers(agent_facing_mcp_session_id(session_id))


def agent_http_headers(agent_session_id: str) -> dict[str, str]:
    """Build MCP headers for the active engine or a directly registered lab."""
    from nika.mcp.gateway.session_registry import get_session

    active = _trial_gateway.get()
    if active is not None:
        _gateway_for(agent_session_id)
        host_id, _, endpoints = active
        token = endpoints.session_token
    else:
        entry = get_session(agent_session_id)
        host_id = entry.canonical_session_id if entry else None
        token = entry.access_token if entry else ""
    agent_sid = resolve_agent_session_id(
        session_id=host_id, agent_session_id=agent_session_id
    )
    return {SESSION_HEADER: agent_sid, SESSION_TOKEN_HEADER: token}


def _gateway_base_url(session_id: str) -> str:
    from nika.mcp.gateway.session_registry import get_session

    gateway = _gateway_for(session_id)
    if gateway is not None:
        return gateway.gateway_url
    entry = get_session(session_id)
    if entry is None or not entry.gateway_url:
        raise RuntimeError(
            "Start the session's MCP gateway before building HTTP config."
        )
    return entry.gateway_url


def mcp_read_timeout_seconds() -> float:
    """``nika.mcp.read_timeout_sec`` (0 disables the timeout)."""
    from nika.run_config.loader import get_run_config

    return float(get_run_config().nika.mcp.read_timeout_sec)


def http_server_entries(
    server_names: Iterable[str], base_url: str, headers: dict[str, str]
) -> dict:
    """Build the same MCP transport manifest for host and sandbox clients."""
    base = base_url.rstrip("/")
    return {
        name: {
            "transport": "http",
            "url": f"{base}/mcp/{name}/mcp",
            "headers": dict(headers),
        }
        for name in server_names
    }


class MCPServerConfig:
    def __init__(self, session_id: str, *, for_agent: bool = False):
        if not session_id:
            raise ValueError("session_id is required to start MCP servers.")
        self.session_id = session_id
        self.for_agent = for_agent

    def load_http_config(
        self, server_names: list[str], *, base_url: str | None = None
    ) -> dict:
        """Return HTTP MCP client config for *server_names*.

        *base_url* is the gateway as the client reaches it (default: the
        host-facing gateway for this session).
        """
        base = base_url or _gateway_base_url(self.session_id)
        if not self.for_agent:
            base = _rewrite_gateway_base_for_client(base)
        headers = session_http_headers(self.session_id)
        return http_server_entries(server_names, base, headers)

    def load_session_http_config(
        self,
        scenario_name: str,
        *,
        backend: str | None = None,
        base_url: str | None = None,
        telemetry: Iterable[str] | None = None,
        device_profile: str | None = None,
    ) -> dict:
        """Return HTTP MCP config for all servers needed by the session.

        Omitted *backend*, *telemetry*, and *device_profile* come from the
        stored session so dual-backend labs keep the vendor CLI that ran.
        """
        server_names = select_session_servers(
            scenario_name,
            session_id=self.session_id,
            backend=backend,
            telemetry=telemetry,
            device_profile=device_profile,
        )
        return self.load_http_config(server_names, base_url=base_url)


def load_session_mcp_config(
    session_id: str,
    scenario_name: str,
    *,
    backend: str | None = None,
    phase: str | None = None,
    for_agent: bool = False,
    base_url: str | None = None,
) -> dict:
    """Session-scoped HTTP MCP config for a client on the host.

    With *phase*, only that phase's servers are returned (see
    :func:`~agent.runtime.contract.filter_phase_servers`).
    Set *for_agent* when the client belongs to a host-run agent.
    """
    # ISP scenarios support both lab backends, and telemetry is chosen per
    # session. The gateway only mounts servers for what was actually started.
    servers = MCPServerConfig(
        session_id=session_id, for_agent=for_agent
    ).load_session_http_config(scenario_name, backend=backend, base_url=base_url)
    return servers if phase is None else filter_phase_servers(servers, phase)


def _host_can_resolve(hostname: str) -> bool:
    try:
        socket.getaddrinfo(hostname, None)
        return True
    except OSError:
        return False


def _rewrite_gateway_base_for_client(base: str) -> str:
    """Map sandbox-facing URLs to something the current process can dial."""
    if not base:
        return base
    if base.startswith("http://0.0.0.0:"):
        base = "http://127.0.0.1:" + base.removeprefix("http://0.0.0.0:")
    elif base.startswith("https://0.0.0.0:"):
        base = "https://127.0.0.1:" + base.removeprefix("https://0.0.0.0:")
    # Linux hosts typically cannot resolve host.docker.internal (microVMs can).
    if SANDBOX_GATEWAY_HOST_BRIDGE in base and not _host_can_resolve(
        SANDBOX_GATEWAY_HOST_BRIDGE
    ):
        base = base.replace(SANDBOX_GATEWAY_HOST_BRIDGE, "127.0.0.1")
    return base


def _phase_timeout_sec() -> float:
    try:
        return mcp_read_timeout_seconds()
    except Exception:  # noqa: BLE001 - fall back when no run config is loadable
        return 120.0


def _http_advance_submission_phase(
    session_id: str,
    base: str,
    *,
    token: str,
    diagnosis_report: str = "",
) -> dict:
    """Freeze the report and advance the phase on the trial's gateway."""
    from nika.mcp.gateway.phase import PHASE_TOKEN_HEADER

    url = f"{base}/gateway/sessions/{session_id}/phase"
    payload = {"phase": SUBMISSION, "diagnosis_report": diagnosis_report}
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            SESSION_HEADER: session_id,
            PHASE_TOKEN_HEADER: token,
        },
        method="POST",
    )
    try:
        # The lab host freezes the report and builds the submission catalog; a
        # busy lab host can take well over 10 s.
        timeout = _phase_timeout_sec() or None
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                raise RuntimeError(
                    f"MCP phase advance failed with HTTP {response.status}"
                )
            payload = json.load(response)
            context = payload.get("submission_context")
            if (
                not isinstance(context, dict)
                or not SubmissionContext.__required_keys__ <= context.keys()
            ):
                raise RuntimeError("MCP phase advance returned no submission context")
            return context
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"MCP phase advance failed: HTTP {exc.code}: {body}"
        ) from exc


def begin_submission_mcp_phase(session_id: str, diagnosis_report: str = "") -> dict:
    """Freeze diagnosis, advance the gateway, and return the submission context.

    The gateway's phase-advance endpoint requires a per-session secret that
    never enters a sandbox, so an agent cannot fetch the fault ontology and
    resource catalog mid-diagnosis. The sandbox manager calls this between the
    agent's diagnosis and submission steps.
    """
    gateway = _gateway_for(session_id)
    if gateway is None or not gateway.gateway_url or not gateway.phase_token:
        raise RuntimeError(
            "An active gateway with a phase token is required for an MCP phase advance."
        )
    base = _rewrite_gateway_base_for_client(gateway.gateway_url.rstrip("/"))
    return _http_advance_submission_phase(
        agent_facing_mcp_session_id(session_id),
        base,
        token=gateway.phase_token,
        diagnosis_report=diagnosis_report,
    )
