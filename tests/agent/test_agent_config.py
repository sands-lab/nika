from __future__ import annotations

import os

import pytest

from nika.agents.config import (
    apply_custom_provider_env,
    resolve_agent_model,
    resolve_agent_type,
    resolve_judge_model,
    resolve_judge_provider,
    resolve_llm_provider,
    resolve_max_steps,
    resolve_max_tokens,
    resolve_reasoning_effort,
)
from nika.run_config.loader import merge_cli, set_run_config
from nika.run_config.schema import RunConfig

pytestmark = pytest.mark.unit


AGENT_SPECS = (
    ("byo.langgraph", "deepseek", "deepseek-v4-flash"),
    ("byo.mcp_agent", "deepseek", "deepseek-v4-flash"),
    ("byo.autogen", "deepseek", "deepseek-v4-flash"),
    ("cli.claude", "deepseek", "deepseek-v4-flash"),
    ("cli.opencode", "deepseek", "deepseek-v4-flash"),
    ("cli.dsh", "deepseek", "deepseek-v4-flash"),
    ("cli.codex", "openai", "gpt-5-mini"),
    ("sdk.claude_sdk", "deepseek", "deepseek-v4-flash"),
    ("sdk.codex_sdk", "openai", "gpt-5-mini"),
    ("community.sade", "deepseek", "deepseek-v4-flash"),
)


def test_effective_agent_and_judge_settings():
    model = "deepseek-v4-flash"
    agent = {
        "type": "byo.langgraph",
        "provider": "openai",
        "model": model,
        "max_steps": 20,
    }
    judge = {"provider": "deepseek", "model": model}
    set_run_config(RunConfig.model_validate({"agent": agent, "nika": {"judge": judge}}))
    assert resolve_agent_type() == "byo.langgraph"
    assert resolve_max_steps() == 20
    assert (resolve_judge_provider(), resolve_judge_model()) == ("deepseek", model)
    assert resolve_agent_model("byo.langgraph") == model
    assert resolve_llm_provider(agent_type="mock") is None
    with pytest.raises(ValueError, match="not supported"):
        resolve_llm_provider("openai", agent_type="cli.claude")
    assert resolve_llm_provider("deepseek", agent_type="cli.claude") == "deepseek"


def test_reasoning_effort_precedence():
    set_run_config(RunConfig())
    for agent in (
        "byo.langgraph",
        "cli.claude",
        "cli.opencode",
        "cli.dsh",
        "sdk.codex_sdk",
    ):
        assert resolve_reasoning_effort(agent) == "medium"
    assert resolve_reasoning_effort("community.sade") is None
    assert resolve_reasoning_effort("mock") is None
    agent = {"type": "cli.codex", "provider": "openai", "reasoning_effort": "low"}
    set_run_config(RunConfig.model_validate({"agent": agent}))
    assert resolve_reasoning_effort("cli.codex") == "low"
    assert resolve_reasoning_effort("cli.codex", "high") == "high"


def test_configured_model_and_supported_limits():
    base = RunConfig.model_validate(
        {
            "agent": {
                "type": "byo.langgraph",
                "provider": "deepseek",
                "model": "deepseek-v4-flash",
                "max_steps": 7,
            }
        }
    )
    for name, provider, model in AGENT_SPECS:
        codex = name in ("cli.codex", "sdk.codex_sdk")
        agent = {
            "type": name,
            "provider": provider,
            "model": model,
            "max_steps": 9,
            "max_tokens": 4096,
            "reasoning_effort": "low",
        }
        set_run_config(RunConfig.model_validate({"agent": agent}))
        assert resolve_agent_type(None) == name
        assert resolve_llm_provider(None, agent_type=name) == provider
        assert resolve_agent_model(name, None) == model
        assert resolve_max_steps(None) == 9
        assert resolve_max_tokens(name) == (
            None if codex or name == "community.sade" else 4096
        )
        if name in ("byo.langgraph", "cli.codex", "sdk.codex_sdk"):
            assert resolve_reasoning_effort(name) == "low"

        merged = merge_cli(
            base,
            agent_type=name,
            llm_provider=provider,
            model=model,
            max_steps=11,
        )
        set_run_config(merged)
        assert resolve_agent_type(None) == name
        assert resolve_llm_provider(None, agent_type=name) == provider
        assert resolve_agent_model(name, None) == model
        assert resolve_max_steps(None) == 11
    assert resolve_max_tokens("mock") is None


def test_switching_from_custom_clears_the_endpoint(monkeypatch):
    for key in ("NIKA_CUSTOM_MODEL", "NIKA_CUSTOM_BASE_URL"):
        monkeypatch.setenv(key, "stale")
    url = "http://example.com/v1"
    agent = {
        "type": "byo.langgraph",
        "provider": "custom",
        "model": "otel-31b",
        "base_url": url,
    }
    apply_custom_provider_env(RunConfig.model_validate({"agent": agent}))
    assert os.environ["NIKA_CUSTOM_MODEL"] == "otel-31b"
    assert os.environ["NIKA_CUSTOM_BASE_URL"] == url
    agent["provider"] = "openai"
    del agent["model"]
    apply_custom_provider_env(RunConfig.model_validate({"agent": agent}))
    assert "NIKA_CUSTOM_BASE_URL" not in os.environ
    assert "NIKA_CUSTOM_MODEL" not in os.environ
