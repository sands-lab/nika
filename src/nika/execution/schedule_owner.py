"""Process ownership and Linux pidfd supervision for scheduled sessions."""

from __future__ import annotations

import ctypes
import errno
import json
import os
import signal
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nika.utils.errors import NikaRuntimeError
from nika.utils.logger import log_event
from nika.utils.session_artifacts import write_json_atomic

if TYPE_CHECKING:
    from nika.execution.schedule import SessionScheduler
    from nika.remote.schedule import RemoteSessionScheduler


class ScheduleError(NikaRuntimeError, RuntimeError):
    """A required scheduled operation failed or missed its active window."""


_RUNNERS: dict[str, SessionScheduler | RemoteSessionScheduler] = {}
_RUNNERS_LOCK = threading.Lock()
_SESSION_ID_RESOLVER: Callable[[str], str] | None = None


def register_runner[T: SessionScheduler | RemoteSessionScheduler](
    session_id: str, factory: Callable[[], T]
) -> T:
    with _RUNNERS_LOCK:
        if session_id in _RUNNERS:
            raise ValueError("This session already has a scheduler")
        runner = factory()
        _RUNNERS[session_id] = runner
        return runner


def exact_runner(session_id: str):
    with _RUNNERS_LOCK:
        return _RUNNERS.get(session_id)


def claim_runner(
    session_id: str, runner: SessionScheduler | RemoteSessionScheduler
) -> None:
    """Register *runner* for *session_id* unless another runner owns it."""
    with _RUNNERS_LOCK:
        existing = _RUNNERS.get(session_id)
        if existing is not None and existing is not runner:
            raise ValueError("This session already has an active scheduler")
        _RUNNERS[session_id] = runner


def release_runner(
    session_id: str,
    runner: SessionScheduler | RemoteSessionScheduler,
    *,
    owner_path: Path | None = None,
) -> None:
    """Unregister *runner* for *session_id* only if it is still the registered owner."""
    with _RUNNERS_LOCK:
        if _RUNNERS.get(session_id) is runner:
            _RUNNERS.pop(session_id, None)
            if owner_path:
                owner_path.unlink(missing_ok=True)


def register_session_id_resolver(resolver: Callable[[str], str]) -> None:
    """Register the MCP gateway canonical session-ID resolver."""
    global _SESSION_ID_RESOLVER
    _SESSION_ID_RESOLVER = resolver


def _resolve_canonical_session_id(session_id: str) -> str:
    if _SESSION_ID_RESOLVER is not None:
        return _SESSION_ID_RESOLVER(session_id)
    from nika.utils.session_store import SessionStore

    meta = SessionStore().find_by_agent_session_id(session_id)
    return str(meta["session_id"]) if meta else session_id


def _process_start(pid: int) -> str | None:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def write_schedule_owner(directory: Path, session_id: str) -> None:
    handler = signal.getsignal(signal.SIGTERM)
    if getattr(handler, "__module__", "") == "nika.workflows.benchmark._trial_worker":
        write_json_atomic(
            directory / "schedule-owner.json",
            {
                "session_id": session_id,
                "pid": os.getpid(),
                "process_start": _process_start(os.getpid()),
            },
        )


def cancel_session_schedule(meta: dict[str, Any]) -> bool:
    """Drain an owning worker before external session teardown."""
    sid = str(meta.get("session_id") or "")
    with _RUNNERS_LOCK:
        local = _RUNNERS.get(sid)
    if local is not None:
        try:
            local.close()
        except ScheduleError as exc:
            log_event("schedule_cleanup_error", str(exc), session_id=sid)
        return False
    directory = meta.get("session_dir")
    if not directory:
        return False
    owner_path = Path(directory) / "schedule-owner.json"
    try:
        owner = json.loads(owner_path.read_text())
    except FileNotFoundError:
        return False
    pid = owner["pid"]
    if (
        owner.get("session_id") != sid
        or pid == os.getpid()
        or not owner.get("process_start")
        or _process_start(pid) != owner.get("process_start")
    ):
        return False
    from nika.utils.session_store import SessionStore

    # The worker's existing SIGTERM handler runs scheduler and session cleanup.
    # Some Python builds omit pidfd wrappers even when libc supports them.
    libc = ctypes.CDLL(None, use_errno=True)
    libc.pidfd_open.argtypes = [ctypes.c_int, ctypes.c_uint]
    libc.pidfd_send_signal.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint,
    ]
    descriptor = libc.pidfd_open(pid, 0)
    if descriptor < 0:
        error = ctypes.get_errno()
        if error == errno.ESRCH:
            return False
        raise OSError(error, "Cannot open schedule worker process handle")
    try:
        if _process_start(pid) != owner.get("process_start"):
            return False
        if libc.pidfd_send_signal(descriptor, signal.SIGTERM, None, 0) < 0:
            error = ctypes.get_errno()
            if error == errno.ESRCH:
                return False
            raise OSError(error, "Cannot interrupt schedule worker")
    finally:
        os.close(descriptor)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            SessionStore().get_session(sid)
        except FileNotFoundError:
            return True
        if _process_start(pid) != owner.get("process_start"):
            return False
        time.sleep(0.1)
    raise ScheduleError(
        f"Session {sid} worker did not finish cancellation within 60 seconds"
    )


def scheduler_for(session_id: str) -> SessionScheduler | RemoteSessionScheduler | None:
    canonical = _resolve_canonical_session_id(session_id)
    with _RUNNERS_LOCK:
        return _RUNNERS.get(canonical)
