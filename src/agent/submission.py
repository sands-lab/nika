"""Structured submission with the agent's own model.

Agents that do not override :meth:`~agent.base.DiagnosisAgent.submit` get
:func:`submit_with_agent_model`: a LangGraph ReAct agent with only the task MCP
``submit`` tool, the same worker ``byo.langgraph`` uses. It sees only the
frozen report, the fault ontology, and the resource catalog.
"""

from __future__ import annotations

import os
from typing import Any, Protocol

from agent.runtime.contract import ENV_ANTHROPIC_BASE_URL, ENV_OPENAI_BASE_URL

__all__ = ["submit_with_agent_model"]


class _SubmissionAgent(Protocol):
    llm_provider: str | None
    model: str | None
    reasoning_effort: str | None
    max_tokens: int | None
    max_steps: int
    trace_dir: str


async def submit_with_agent_model(
    agent: _SubmissionAgent,
    diagnosis_report: str,
    context: dict[str, Any],
) -> str:
    """Structured submission with the agent's model and ``max_steps`` budget."""
    if not agent.llm_provider or not agent.model:
        raise RuntimeError(
            "The default submission uses the agent's model: the run needs a "
            "provider and a model, or the agent must override submit()."
        )
    try:
        from agent.byo.langgraph.phases.submission import SubmissionPhase
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            f"The default submission needs {exc.name}: install the agent "
            "SDK's 'submission' extra, or override submit()."
        ) from exc

    # The proxy exposes one client family. Both providers can use either API.
    provider = agent.llm_provider
    if (
        provider in ("custom", "deepseek")
        and not os.getenv(ENV_OPENAI_BASE_URL, "").strip()
        and os.getenv(ENV_ANTHROPIC_BASE_URL, "").strip()
    ):
        provider = "anthropic"
    phase = SubmissionPhase(
        llm_provider=provider,
        model=agent.model,
        reasoning_effort=agent.reasoning_effort,
        max_tokens=agent.max_tokens,
        max_steps=agent.max_steps,
    )
    return await phase.run(diagnosis_report, context, trace_dir=agent.trace_dir)
