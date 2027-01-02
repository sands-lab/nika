"""Shared diagnosis and submission turns for prompt-based harnesses."""

from __future__ import annotations

from abc import ABC, abstractmethod

from agent.base import DiagnosisAgent
from agent.protocols import DIAGNOSIS, SUBMISSION
from agent.utils.submission_context import submission_user_prompt
from agent.utils.template import OVERALL_DIAGNOSIS_PROMPT, SUBMIT_PROMPT_TEMPLATE


class PromptAgent(DiagnosisAgent, ABC):
    """Run each phase with a separate system instruction and user message."""

    llm_provider: str

    def __init__(
        self,
        session_id: str,
        model: str | None = "gpt-4.1-mini",
        max_steps: int = 20,
        *,
        llm_provider: str,
        reasoning_effort: str | None = None,
        max_tokens: int | None = None,
        stream_output: bool = True,
    ) -> None:
        super().__init__(
            session_id,
            model=model,
            llm_provider=llm_provider,
            max_steps=max_steps,
            reasoning_effort=reasoning_effort,
            max_tokens=max_tokens,
            stream_output=stream_output,
        )

    @abstractmethod
    async def _run_phase(self, phase: str, instruction: str, prompt: str) -> str: ...

    async def diagnose(self, task_description: str) -> str:
        return await self._run_phase(
            DIAGNOSIS, OVERALL_DIAGNOSIS_PROMPT, f"Task: {task_description}"
        )

    async def submit(self, diagnosis_report: str, context: dict) -> str:
        return await self._run_phase(
            SUBMISSION,
            SUBMIT_PROMPT_TEMPLATE,
            submission_user_prompt(diagnosis_report, context),
        )
