"""List lab containers bound to a running session."""

from __future__ import annotations

from typing import Any

from nika.runtime.session_containers import list_local_session_containers
from nika.utils.session_store import SessionStore


def list_session_containers(
    session_id: str | None = None,
    *,
    store: SessionStore | None = None,
) -> tuple[str, str, list[dict[str, Any]]]:
    """Return session id, lab name, and running container rows for the session."""
    from nika.remote.config import is_remote_enabled

    if is_remote_enabled():
        from nika.remote.workflows import remote_list_session_containers

        return remote_list_session_containers(session_id, store=store)

    return list_local_session_containers(session_id, store=store)
