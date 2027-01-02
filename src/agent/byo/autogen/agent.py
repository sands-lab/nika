"""AutoGen AgentChat agent.

Two-phase troubleshooting pipeline on :class:`~agent.base.DiagnosisAgent`;
each phase is an AutoGen ``AssistantAgent`` with the phase's MCP tools.
"""

from __future__ import annotations

import logging

from agent.byo.autogen.runner import run_autogen_phase
from agent.byo.prompt import PromptAgent
from agent.utils.loggers import MessageLogger
from agent.utils.mcp_client import session_mcp_config

logging.basicConfig(level=logging.INFO)


class AutogenAgent(PromptAgent):
    """Two-phase troubleshooting agent using AutoGen ``AssistantAgent``."""

    async def _run_phase(self, phase: str, instruction: str, prompt: str) -> str:
        if self.model is None:
            raise ValueError("The run has no model.")
        return await run_autogen_phase(
            name=phase,
            system_message=instruction,
            task=prompt,
            server_configs=session_mcp_config(phase),
            model=self.model,
            provider=self.llm_provider,
            reasoning_effort=self.reasoning_effort,
            max_tokens=self.max_tokens,
            max_steps=self.max_steps,
            logger=MessageLogger(phase=phase, session_dir=self.trace_dir),
        )
