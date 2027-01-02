"""List and inspect runtime session documents."""

from __future__ import annotations

from nika.utils.session_resolve import resolve_session_id
from nika.utils.session_store import SessionStore


def list_sessions(*, running_only: bool = True) -> list[dict]:
    """Return session index rows, newest first."""
    from nika.remote.config import is_remote_enabled

    if is_remote_enabled():
        from nika.remote.workflows import remote_list_sessions

        return remote_list_sessions(running_only=running_only)

    store = SessionStore()
    if running_only:
        return store.list_running_sessions()
    return store.list_all_sessions()


def inspect_session(session_id: str | None = None) -> tuple[dict, list[dict]]:
    """Return session metadata and failure injection records."""
    store = SessionStore()
    resolved_id = resolve_session_id(session_id, store=store)
    data = store.get_session(resolved_id)
    injections = list(data.pop("failure_injections", []))
    return data, injections
