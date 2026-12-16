"""Shared structured result builders for lab and fault verification."""

from __future__ import annotations

from typing import Any, ClassVar, Protocol


class _HasRootCauseName(Protocol):
    root_cause_name: Any


class _HasClassRootCauseName(Protocol):
    root_cause_name: ClassVar[Any]


def build_verify_result(
    failure: _HasRootCauseName | _HasClassRootCauseName,
    verified: bool,
    details: dict[str, Any],
) -> dict[str, Any]:
    """Return the standard verification payload for a fault check."""
    return {
        "verified": verified,
        "fault_type": str(failure.root_cause_name),
        "details": details,
    }


def build_lab_verify_result(
    *,
    scenario_name: str,
    verified: bool,
    checks: dict[str, bool],
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the standard verification payload for a lab readiness check."""
    return {
        "verified": verified,
        "scenario_name": scenario_name,
        "checks": dict(checks),
        "details": details or {},
    }
