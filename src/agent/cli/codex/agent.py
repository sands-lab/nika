"""Codex CLI troubleshooting agent."""

from agent.cli.agent import WorkerAgent
from agent.cli.codex.codex_worker import CodexWorker


class CodexAgent(WorkerAgent):
    """Codex CLI and SDK use the same run options."""

    def __init__(
        self,
        session_id: str,
        model: str = "gpt-5.4-mini",
        reasoning_effort: str | None = None,
        max_steps: int = 20,
        *,
        llm_provider: str,
        stream_output: bool = True,
    ) -> None:
        super().__init__(
            session_id,
            model=model,
            llm_provider=llm_provider,
            max_steps=max_steps,
            reasoning_effort=reasoning_effort,
            stream_output=stream_output,
        )


class CodexCliAgent(CodexAgent):
    worker_class = CodexWorker
