"""In-process MCP gateway session phase state."""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Literal, NamedTuple

from agent.protocols import DIAGNOSIS, SUBMISSION
from nika.utils.agent_session_id import resolve_agent_session_id

Phase = Literal["diagnosis", "submission"]

_lock = Lock()
_sessions: dict[str, GatewaySession] = {}
# MCP transport session id (``mcp-session-id``) -> canonical NIKA session id.
# FastMCP runs a transport session's tools in the context of its initialize
# request, so later requests must keep the NIKA session they initialized with.
_transport_owners: dict[str, str] = {}


@dataclass
class GatewaySession:
    """Gateway binding for one lab session.

    Agents send the opaque ``agent_session_id`` in ``X-Session-Id``. The host
    uses ``canonical_session_id`` to find the same entry by its SessionStore key.
    """

    agent_session_id: str
    canonical_session_id: str
    scenario_name: str
    phase: Phase = DIAGNOSIS
    session_dir: str = ""
    gateway_url: str | None = None
    access_policy: dict[str, Any] = field(default_factory=dict)
    tool_call_limits: dict[str, int] = field(default_factory=dict)
    tool_call_counts: dict[str, int] = field(default_factory=dict)
    node_roles: dict[str, str] = field(default_factory=dict)
    node_capabilities: dict[str, tuple[str, ...]] = field(default_factory=dict)
    collector_nodes: frozenset[str] = frozenset()
    # Native router -> the CLI tool that inspects it instead of exec_shell.
    native_cli_nodes: dict[str, str] = field(default_factory=dict)
    # Diagnosis servers selected for the scenario; ``None`` allows every
    # mounted diagnosis server.
    diagnosis_servers: frozenset[str] | None = None
    # Secret that MCP clients send in ``X-Session-Token``. The session id
    # alone is guessable, and the gateway may be reachable from other hosts.
    access_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))


def register_session(
    session_id: str,
    *,
    agent_session_id: str,
    scenario_name: str = "",
    session_dir: str = "",
    gateway_url: str | None = None,
    access_policy: dict[str, Any] | None = None,
    node_roles: dict[str, str] | None = None,
    node_capabilities: dict[str, tuple[str, ...]] | None = None,
    collector_nodes: frozenset[str] = frozenset(),
    native_cli_nodes: dict[str, str] | None = None,
    diagnosis_servers: list[str] | None = None,
    tool_call_limits: dict[str, int] | None = None,
) -> None:
    """Bind the opaque transport handle and host key to one gateway session."""
    canonical = session_id
    agent_id = resolve_agent_session_id(
        session_id=canonical, agent_session_id=agent_session_id
    )
    entry = GatewaySession(
        agent_session_id=agent_id,
        canonical_session_id=canonical,
        scenario_name=scenario_name,
        phase=DIAGNOSIS,
        session_dir=session_dir,
        gateway_url=gateway_url,
        access_policy=dict(access_policy or {}),
        tool_call_limits=dict(tool_call_limits or {}),
        node_roles=dict(node_roles or {}),
        node_capabilities=dict(node_capabilities or {}),
        collector_nodes=collector_nodes,
        native_cli_nodes=dict(native_cli_nodes or {}),
        diagnosis_servers=(
            None if diagnosis_servers is None else frozenset(diagnosis_servers)
        ),
    )
    with _lock:
        _sessions[agent_id] = entry
        _sessions[canonical] = entry


def unregister_session(session_id: str) -> None:
    with _lock:
        entry = _sessions.get(session_id)
        if entry is None:
            _sessions.pop(session_id, None)
            return
        _sessions.pop(entry.agent_session_id, None)
        _sessions.pop(entry.canonical_session_id, None)
        for transport_id, owner in list(_transport_owners.items()):
            if owner == entry.canonical_session_id:
                del _transport_owners[transport_id]


def clear_sessions() -> None:
    with _lock:
        _sessions.clear()
        _transport_owners.clear()


def bind_transport_session(transport_id: str, session_id: str) -> None:
    """Record which NIKA session initialized MCP transport *transport_id*."""
    with _lock:
        entry = _sessions.get(session_id)
        if entry is not None:
            _transport_owners.setdefault(transport_id, entry.canonical_session_id)


def transport_session_matches(transport_id: str, session_id: str) -> bool:
    """Return whether *session_id* may use MCP transport *transport_id*."""
    with _lock:
        owner = _transport_owners.get(transport_id)
        if owner is None:
            return True
        entry = _sessions.get(session_id)
        return entry is not None and entry.canonical_session_id == owner


def get_session(session_id: str) -> GatewaySession | None:
    with _lock:
        return _sessions.get(session_id)


def access_token_matches(session_id: str, token: str) -> bool:
    """True when *token* is the access token of registered *session_id*."""
    entry = get_session(session_id)
    return (
        entry is not None
        and bool(token)
        and secrets.compare_digest(entry.access_token, token)
    )


def resolve_canonical_session_id(session_id: str) -> str:
    """Map an agent or canonical handle to the SessionStore key."""
    entry = get_session(session_id)
    if entry is not None:
        return entry.canonical_session_id
    from nika.utils.session_store import SessionStore

    meta = SessionStore().find_by_agent_session_id(session_id)
    return str(meta["session_id"]) if meta else session_id


def advance_phase(session_id: str, phase: Phase) -> None:
    with _lock:
        entry = _sessions.get(session_id)
        if entry is None:
            raise KeyError("MCP gateway session not registered")
        if entry.phase == SUBMISSION and phase != SUBMISSION:
            raise ValueError("MCP phase cannot move back from submission")
        if entry.phase == DIAGNOSIS and phase != SUBMISSION:
            raise ValueError("MCP phase must advance from diagnosis to submission")
        entry.phase = phase


class ToolCallReservation(NamedTuple):
    allowed: bool
    used: int
    reason: str = ""


def reserve_tool_call(
    session_id: str, *, expected_phase: Phase | None = None
) -> ToolCallReservation:
    """Atomically count a primitive call across connections and server mounts."""
    with _lock:
        entry = _sessions.get(session_id)
        if entry is None:
            return ToolCallReservation(False, 0, "session_not_registered")
        if expected_phase is not None and entry.phase != expected_phase:
            return ToolCallReservation(False, 0, "phase_changed")
        used = entry.tool_call_counts.get(entry.phase, 0)
        limit = entry.tool_call_limits.get(entry.phase)
        if limit is not None and used >= limit:
            return ToolCallReservation(False, used, "primitive_tool_budget_exhausted")
        entry.tool_call_counts[entry.phase] = used + 1
        return ToolCallReservation(True, used + 1, "")


def _resolve_canonical_session_id_hook(session_id: str) -> str:
    return resolve_canonical_session_id(session_id)


def _register_scheduler_resolver() -> None:
    from nika.execution.schedule_owner import register_session_id_resolver

    register_session_id_resolver(_resolve_canonical_session_id_hook)


_register_scheduler_resolver()
