"""Shared diagnosis/submission report helpers (leaf module, no agent.base import)."""

from __future__ import annotations

from agent.runtime.contract import ERROR_PREFIX
from agent.utils.loggers import MessageLogger


def max_steps_report(logger: MessageLogger, *, max_steps: int, latest_text: str) -> str:
    """Report for a phase that used its whole ``max_steps`` budget.

    Returns the latest assistant text; with none, an ``ERROR:`` report so the
    pipeline fails the same way for every agent.
    """
    logger.log("max_steps_reached", {"max_steps": max_steps})
    text = (latest_text or "").strip()
    if text:
        return text
    return (
        f"{ERROR_PREFIX} {logger.phase} phase reached max_steps ({max_steps}) "
        "without an assistant report"
    )
