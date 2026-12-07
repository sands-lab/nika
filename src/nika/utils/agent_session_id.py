"""Opaque agent-facing session handles (anti-shortcut for benchmark case keys).

Host/canonical ``session_id`` stays human-readable for trial dirs and SessionStore.
Agents see ``agent_session_id`` only (env, MCP header, sandbox hostname, workspace path).
"""

from __future__ import annotations

from typing import Any, Mapping

from nika.utils.session_id import make_session_id

AGENT_SESSION_TAG = "a"


def make_agent_session_id() -> str:
    """Mint an opaque agent handle: ``YYYYMMDD-HHMMSS-a-{6hex}``."""
    return make_session_id(session_tag=AGENT_SESSION_TAG)


def resolve_agent_session_id(
    session_or_meta: Any | Mapping[str, Any] | None = None,
    *,
    session_id: str | None = None,
    agent_session_id: str | None = None,
    allow_internal: bool = False,
) -> str:
    """Return the opaque session ID. Host tools can opt into the legacy ID.

    Accepts a Session-like object, a metadata mapping, or explicit kwargs.
    """
    if isinstance(session_or_meta, Mapping):
        stored_opaque = session_or_meta.get("agent_session_id")
        stored_internal = session_or_meta.get("session_id")
    else:
        stored_opaque = getattr(session_or_meta, "agent_session_id", None)
        stored_internal = getattr(session_or_meta, "session_id", None)

    opaque = str(agent_session_id or "").strip() or str(stored_opaque or "").strip()
    internal = str(stored_internal or "").strip() or str(session_id or "").strip()
    if opaque and opaque != internal:
        return opaque
    if allow_internal and internal:
        return internal
    raise ValueError("The session requires a non-blank, distinct agent_session_id.")
