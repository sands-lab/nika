"""List and run commands in lab containers bound to a running session."""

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


def exec_command_in_host(
    *,
    host: str,
    command: str,
    session_id: str | None = None,
    timeout: float = 10.0,
) -> str:
    """Run ``command`` on ``host`` within the lab bound to ``session_id``."""
    from nika.runtime.factory import resolve_backend
    from nika.service.lab.host_api import create_host_api
    from nika.utils.session import Session

    session = Session()
    session.load_running_session(session_id=session_id)
    session_meta = {k: v for k, v in session.__dict__.items() if k != "store"}
    api = create_host_api(
        lab_name=session.lab_name,
        backend=resolve_backend(session_meta),
        session_meta=session_meta,
    )
    return api.exec_cmd(host_name=host, command=command, timeout=timeout)
