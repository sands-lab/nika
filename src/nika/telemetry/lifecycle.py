"""Attach telemetry before deployment and start exporters after lab verification."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from nika.telemetry import normalize_telemetry

if TYPE_CHECKING:
    from nika.net_env.base import NetworkEnvBase
    from nika.runtime.base import LabRuntime


def _backend(name: str | None):
    if name == "containerlab":
        from nika.telemetry import containerlab

        return containerlab
    from nika.telemetry import management

    return management


def apply_telemetry(net_env: NetworkEnvBase, kinds: Iterable[str]) -> dict[str, Any]:
    """Attach the management network and return the plan to save with the session."""
    return _backend(net_env.backend).attach(net_env, normalize_telemetry(kinds))


def configure_telemetry(runtime: LabRuntime, plan: dict[str, Any]) -> dict[str, Any]:
    """Configure requested collectors and exporters on the devices that support them."""
    return _backend(plan.get("backend")).configure(runtime, plan)


def telemetry_running(runtime: LabRuntime, plan: dict[str, Any]) -> bool:
    """Check the collectors and exporters for each requested telemetry kind."""
    return _backend(plan.get("backend")).running(runtime, plan)
