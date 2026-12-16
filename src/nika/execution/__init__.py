"""Engine-owned execution primitives: lab lifecycle, faults, schedule, grading."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .containers import list_session_containers
    from .env_start import start_net_env
    from .fault_inject import (
        PreparedFailure,
        inject_failure,
        inject_prepared_failure,
        prepare_failure,
    )
    from .grading import generic_eval, grade_trial
    from .presence import PresenceWatch
    from .schedule import (
        ScheduleError,
        SessionScheduler,
        cancel_session_schedule,
        scheduler_for,
    )
    from .session_close import (
        cleanup_session_sandbox,
        close_session,
        session_net_env,
        wipe_all_containerlab_labs,
        wipe_kathara_labs,
    )
    from .sessions import list_sessions

_EXPORTS = {
    "PreparedFailure": "fault_inject",
    "PresenceWatch": "presence",
    "ScheduleError": "schedule",
    "SessionScheduler": "schedule",
    "cancel_session_schedule": "schedule",
    "cleanup_session_sandbox": "session_close",
    "close_session": "session_close",
    "generic_eval": "grading",
    "grade_trial": "grading",
    "inject_failure": "fault_inject",
    "inject_prepared_failure": "fault_inject",
    "list_session_containers": "containers",
    "list_sessions": "sessions",
    "prepare_failure": "fault_inject",
    "scheduler_for": "schedule",
    "session_net_env": "session_close",
    "start_net_env": "env_start",
    "wipe_all_containerlab_labs": "session_close",
    "wipe_kathara_labs": "session_close",
}

__all__ = [
    "PreparedFailure",
    "PresenceWatch",
    "ScheduleError",
    "SessionScheduler",
    "cancel_session_schedule",
    "cleanup_session_sandbox",
    "close_session",
    "generic_eval",
    "grade_trial",
    "inject_failure",
    "inject_prepared_failure",
    "list_session_containers",
    "list_sessions",
    "prepare_failure",
    "scheduler_for",
    "session_net_env",
    "start_net_env",
    "wipe_all_containerlab_labs",
    "wipe_kathara_labs",
]


def __getattr__(name: str) -> Any:
    """Load execution submodules only when their callers need them."""
    try:
        module_name = _EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
    value = getattr(import_module(f"{__name__}.{module_name}"), name)
    globals()[name] = value
    return value
