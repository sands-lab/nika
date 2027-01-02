"""Built-in configuration and execution share the same provider rules."""

from dataclasses import replace
from unittest.mock import Mock

import pytest

pytestmark = pytest.mark.unit


def test_config_matches_registry():
    from nika.agents.config import resolve_sampling
    from nika.agents.registry import BUILTIN_AGENTS
    from nika.run_config.providers import validate_provider_name
    from nika.run_config.schema import default_run_config

    config = default_run_config()
    for spec in BUILTIN_AGENTS:
        assert (
            resolve_sampling(spec.id, config=config) is not None
        ) == spec.supports_sampling
    assert validate_provider_name("cli.codex", "openai") == "openai"
    with pytest.raises(ValueError, match="not supported"):
        validate_provider_name("cli.codex", "anthropic")


def test_capabilities_follow_the_spec(monkeypatch, capsys):
    from nika.agents import provider_env
    from nika.agents.registry import get_agent_spec
    from nika.agents.sandbox.manager import SandboxManager
    from nika.cli.commands import agent

    manager = SandboxManager(Mock(), backend=Mock())
    monkeypatch.setattr(provider_env, "custom_model_context_window", lambda model: 4096)
    codex = replace(
        get_agent_spec("cli.codex"), id="demo", default_reasoning_effort="high"
    )
    claude = replace(get_agent_spec("sdk.claude_sdk"), id="other")

    def environment(spec, provider):
        return manager._runtime_env(
            spec=spec,
            model="test",
            llm_provider=provider,
            credential_env={},
            sandbox_workspace="/work",
        )

    assert environment(codex, "custom")["MODEL_CONTEXT_WINDOW"] == "4096"
    assert "MODEL_CONTEXT_WINDOW" not in environment(codex, "openai")
    assert (
        environment(claude, "anthropic")["CLAUDE_CODE_STREAM_CLOSE_TIMEOUT"] == "300000"
    )
    monkeypatch.setattr(agent, "BUILTIN_AGENTS", (codex,))
    agent.agent_list()
    assert "reasoning_effort (demo; default high)" in capsys.readouterr().out
