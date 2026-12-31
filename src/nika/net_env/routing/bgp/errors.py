"""Typed errors for BGP plan compilation."""

from __future__ import annotations

from nika.utils.errors import NikaScenarioError


class BgpError(NikaScenarioError):
    """Base error for BGP plan failures."""

    def __init__(self, message: str, *, topology: str | None = None) -> None:
        self.topology = topology
        prefix = f"[{topology}] " if topology else ""
        super().__init__(f"{prefix}{message}")


class BgpConfigError(BgpError):
    """Invalid BGP mode or option."""


class BgpCompileError(BgpError):
    """Routing plan cannot be compiled into a BGP plan."""
