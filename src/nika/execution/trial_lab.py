"""Process-scoped handle for the active restored trial lab (e.g., Firecracker).

Shared by :mod:`nika.firecracker.trial` (which sets and clears the active lab)
and :mod:`nika.benchmark_engine.engine` (which attaches trials to it), so the
engine does not depend on :mod:`nika.firecracker`.
"""

from __future__ import annotations

from typing import Any, Protocol


class TrialLabProtocol(Protocol):
    case: Any

    def attach(
        self,
        *,
        session_id: str,
        result_dir: str | None = None,
        session_dir: str | None = None,
    ) -> str: ...


_active: TrialLabProtocol | None = None


def set_active_trial_lab(lab: TrialLabProtocol | None) -> None:
    """Set or clear the trial lab active in this process."""
    global _active
    _active = lab


def active_trial_lab() -> TrialLabProtocol | None:
    """The trial lab this process is running in, if any."""
    return _active
