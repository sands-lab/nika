"""Typed errors for routing plan compilation."""

from __future__ import annotations

from nika.utils.errors import NikaScenarioError


class RoutingPlanError(NikaScenarioError):
    """Base error for routing plan and configuration failures."""

    def __init__(self, message: str, *, topology: str | None = None) -> None:
        self.topology = topology
        prefix = f"[{topology}] " if topology else ""
        super().__init__(f"{prefix}{message}")


class IgpConfigError(RoutingPlanError):
    """Invalid IGP configuration or unsupported option combination."""


class PlanCompileError(RoutingPlanError):
    """Topology cannot be compiled into a runnable routing plan."""
