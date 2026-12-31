"""Options shared by agent and benchmark commands."""

from typing import Annotated

import typer

from agent.runtime.contract import REASONING_EFFORT_LEVELS

Provider = Annotated[
    str | None,
    typer.Option(
        "-p", "--provider", help="LLM provider: openai, anthropic, deepseek, custom."
    ),
]
Model = Annotated[
    str | None,
    typer.Option(
        "-m", "--model", help="Model id (default: agent.model in run config)."
    ),
]
MaxSteps = Annotated[
    int | None,
    typer.Option(
        "-n",
        "--max-steps",
        help="Max steps per phase (default: agent.max_steps in run config).",
    ),
]
ReasoningEffort = Annotated[
    str | None,
    typer.Option(
        "-e",
        "--reasoning-effort",
        help=(
            "Reasoning effort for byo, Codex, Claude, cli.opencode, and cli.dsh "
            "agents: none, minimal, low, medium, high, xhigh, max (default: "
            "agent.reasoning_effort, else medium). Supported levels vary by "
            "harness (byo.mcp_agent: none/low/medium/high; Codex omits max)."
        ),
    ),
]
AccessRole = Annotated[
    str | None,
    typer.Option("--role", help="Diagnosis access role (default: agent.access.role)."),
]
BaseUrl = Annotated[
    str | None,
    typer.Option(
        "--base-url",
        help=(
            "Inference endpoint URL (default: agent.base_url). "
            "OpenAI-style API root, usually ending in /v1. "
            "Used only with provider=custom, where it is required."
        ),
    ),
]
RunConfigPath = Annotated[
    str | None,
    typer.Option(
        "--run-config",
        help="Path to config/nika.yaml (default: $NIKA_RUN_CONFIG or config/nika.yaml).",
    ),
]


def validate_reasoning_effort(reasoning_effort: str | None) -> None:
    if reasoning_effort is not None and reasoning_effort not in REASONING_EFFORT_LEVELS:
        raise typer.BadParameter(
            f"reasoning_effort must be one of {', '.join(REASONING_EFFORT_LEVELS)}"
        )
