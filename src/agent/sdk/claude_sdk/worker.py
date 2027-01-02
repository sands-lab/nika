"""Claude Agent SDK worker — one phase per ClaudeSDKClient session."""

from __future__ import annotations

from typing import Any

from agent.cli.claude.config import claude_env, sdk_isolation_options
from agent.cli.worker_common import PhaseWorker
from agent.protocols import SUBMISSION
from agent.sdk.claude_sdk.transcript import ClaudeSdkTranscript, run_claude_sdk_query
from agent.sdk.mcp import to_sdk_mcp_servers
from agent.utils.loggers import render_prompt
from agent.utils.reasoning_effort import map_anthropic_effort
from agent.utils.skills import CLAUDE_SETTING_SOURCES, claude_skills_package_dir


class ClaudeSdkWorker(PhaseWorker):
    separate_system_prompt = True
    model_label = "Claude"

    async def run(self, prompt: str) -> str:
        try:
            from claude_agent_sdk import ClaudeAgentOptions
        except ImportError as exc:
            raise RuntimeError(
                "claude-agent-sdk is not installed in the agent environment."
            ) from exc

        mcp_servers = to_sdk_mcp_servers(self.mcp_servers())
        sdk_env = claude_env(max_tokens=self.max_tokens)

        options_kwargs: dict[str, Any] = {
            "system_prompt": self.system_prompt,
            "model": self.model,
            "mcp_servers": mcp_servers,
            # claude --max-turns counts model responses: the shared max_steps unit.
            "max_turns": self.max_steps,
            "permission_mode": "bypassPermissions",
            "env": sdk_env,
            "effort": map_anthropic_effort(self.reasoning_effort),
            **sdk_isolation_options(),
        }
        skills_dir = claude_skills_package_dir()
        if skills_dir is not None and self.phase != SUBMISSION:
            options_kwargs["cwd"] = str(skills_dir)
            options_kwargs["setting_sources"] = CLAUDE_SETTING_SOURCES

        self._logger.log(
            "prompt",
            {
                "text": render_prompt(
                    [("system", self.system_prompt), ("human", prompt)]
                )
            },
        )
        try:
            return await run_claude_sdk_query(
                ClaudeAgentOptions(**options_kwargs),
                prompt,
                logger=self._logger,
                transcript=ClaudeSdkTranscript(
                    self._logger, model=self.required_model()
                ),
                max_steps=self.max_steps,
            )
        except Exception as exc:  # noqa: BLE001 - return SDK error to caller
            return f"ERROR: {exc}"
