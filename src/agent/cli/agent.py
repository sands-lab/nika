"""Run a CLI or provider SDK worker for the requested phase."""

from __future__ import annotations

from typing import ClassVar

from agent.byo.prompt import PromptAgent
from agent.cli.worker_common import PhaseWorker
from agent.protocols import DIAGNOSIS
from agent.utils.skills import diagnosis_prompt_with_skills


class WorkerAgent(PromptAgent):
    """Only the worker handles the provider's transport and events."""

    worker_class: ClassVar[type[PhaseWorker]]

    def __init__(
        self,
        session_id: str,
        model: str | None = None,
        max_steps: int = 20,
        *,
        llm_provider: str,
        max_tokens: int | None = None,
        reasoning_effort: str | None = None,
        stream_output: bool = True,
    ) -> None:
        super().__init__(
            session_id,
            model=self.worker_class.resolve_model(model),
            llm_provider=llm_provider,
            max_steps=max_steps,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
            stream_output=stream_output,
        )

    async def _run_phase(self, phase: str, instruction: str, prompt: str) -> str:
        if phase == DIAGNOSIS:
            instruction = diagnosis_prompt_with_skills(instruction)
        system_prompt = None
        if self.worker_class.separate_system_prompt:
            system_prompt = instruction
        else:
            prompt = f"{instruction}\n\n{prompt}"
        worker = self.worker_class(
            session_id=self.session_id,
            session_dir=self.session_dir,
            trace_dir=self.trace_dir,
            phase=phase,
            model=self.model,
            llm_provider=self.llm_provider,
            max_steps=self.max_steps,
            reasoning_effort=self.reasoning_effort,
            max_tokens=self.max_tokens,
            stream_output=self.stream_output,
            system_prompt=system_prompt,
        )
        return await worker.run(prompt)
