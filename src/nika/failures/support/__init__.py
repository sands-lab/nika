"""Shared utilities used by multiple failure implementations.

Failure-specific helpers live next to their failure modules. Keep only
cross-domain helpers here (CPU quota, P4 gateway ops, Kubernetes bases,
scenario probe paths, inject param derivation, polling).
"""

from __future__ import annotations

from typing import Any


def audit_state(failure: Any) -> dict[str, Any]:
    """Return the public per-failure probe baseline dictionary."""
    state = getattr(failure, "audit_state", None)
    if not isinstance(state, dict):
        state = {}
        failure.audit_state = state
    return state
