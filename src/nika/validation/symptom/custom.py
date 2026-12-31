"""Custom evaluate_symptom handlers for failures with domain-specific gates."""

from __future__ import annotations

from typing import Any

from nika.failures.base import CustomProbes


def get_custom_probes(failure: str) -> CustomProbes | None:
    """Load the probe pair declared by this registered failure ID."""
    from nika.failures.registry import get_failure_class

    cls = get_failure_class(failure)
    if cls is None or cls.symptom_probe != "custom":
        return None
    return cls.custom_probes()


def evaluate_custom_baseline(
    failure: str, instance: Any, params: Any
) -> tuple[bool, dict[str, Any]] | None:
    """Return the healthy pre-inject reading, or ``None`` without a baseline."""
    probes = get_custom_probes(failure)
    return None if probes is None else probes.baseline(instance, params)


def evaluate_custom_symptom(
    failure: str, instance: Any, params: Any
) -> tuple[bool, dict[str, Any]]:
    probes = get_custom_probes(failure)
    if probes is None:
        return False, {"error": f"no_custom_handler:{failure}"}
    return probes.symptom(instance, params)
