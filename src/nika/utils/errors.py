"""Shared exceptions."""

from __future__ import annotations

__all__ = ["AgentTimeoutError"]


class AgentTimeoutError(RuntimeError):
    """The agent run exceeded ``agent.timeout_sec``."""
