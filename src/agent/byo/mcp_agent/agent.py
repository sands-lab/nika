"""mcp-agent SDK agent.

Two-phase troubleshooting pipeline on :class:`~agent.base.DiagnosisAgent`;
each phase runs inside an ``MCPApp`` context.
"""

from __future__ import annotations

import logging

from agent.base import max_steps_report
from agent.byo.mcp_agent.config import (
    build_mcp_agent_settings,
    build_mcp_request_params,
)
from agent.byo.mcp_agent.llm import create_logged_augmented_llm
from agent.byo.prompt import PromptAgent
from agent.protocols import DIAGNOSIS
from agent.runtime.task import current_task
from agent.utils.loggers import MessageLogger
from agent.utils.mcp_client import session_mcp_config

# Import after agent.byo.mcp_agent.config, which installs the pydantic warning filter.
from mcp_agent.agents.agent import Agent  # isort: skip
from mcp_agent.app import MCPApp  # isort: skip

logging.basicConfig(level=logging.INFO)


class McpAgent(PromptAgent):
    """Two-phase troubleshooting agent using mcp-agent ``Agent`` + AugmentedLLM."""

    async def _run_phase(self, phase: str, instruction: str, prompt: str) -> str:
        if self.model is None:
            raise ValueError("The run has no model.")
        settings = build_mcp_agent_settings(
            model=self.model,
            provider=self.llm_provider,
            reasoning_effort=self.reasoning_effort,
        )
        app = MCPApp(name="mcp_agent", settings=settings, session_id=self.session_id)
        async with app.run():
            logger = MessageLogger(phase=phase, session_dir=self.session_dir)
            params = build_mcp_request_params(
                model=self.model,
                max_steps=self.max_steps,
                reasoning_effort=self.reasoning_effort,
                max_tokens=self.max_tokens,
                provider=self.llm_provider,
                sampling=current_task().llm.sampling(),
            )
            agent = Agent(
                name=phase,
                instruction=instruction,
                server_names=list(session_mcp_config(phase)),
            )
            async with agent:
                llm = create_logged_augmented_llm(
                    agent=agent,
                    trace_logger=logger,
                    default_request_params=params,
                    provider=self.llm_provider,
                )
                await agent.attach_llm(llm=llm)
                result = await llm.generate_str(prompt, request_params=params)
                if phase == DIAGNOSIS and llm.max_iterations_reached:
                    return max_steps_report(
                        logger, max_steps=self.max_steps, latest_text=llm.last_text
                    )
                return result
