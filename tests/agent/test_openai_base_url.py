"""Unit tests: OpenAI-compatible base URL wiring for BYO agents."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from agent.byo.autogen.runner import create_model_client
from agent.byo.mcp_agent.config import (
    _openai_settings_for_provider,
    build_mcp_agent_settings,
    build_mcp_request_params,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("provider", ["openai", "custom"])
def test_mcp_agent_uses_sandbox_endpoint(monkeypatch, provider):
    # The host points both providers at the standard client variables.
    monkeypatch.setenv("OPENAI_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-or-test")
    settings = _openai_settings_for_provider("openai/gpt-4o-mini", provider)

    assert settings.base_url == "https://openrouter.ai/api/v1"
    assert settings.api_key == "sk-or-test"
    assert settings.default_model == "openai/gpt-4o-mini"


@pytest.mark.parametrize(
    "provider,model,key,base",
    [
        ("custom", "openai/gpt-4o-mini", None, "https://openrouter.ai/api/v1"),
        ("custom", "m", "sk-test", "http://example:8000/v1"),
        ("openai", "gpt-5-mini", "sk-test", None),
        ("deepseek", "deepseek-chat", "sk-ds", None),
        ("deepseek", "deepseek-chat", "sk-ds", "http://example:8000/v1"),
        ("openai", "gpt-5-mini", "sk-test", "http://example:8000/v1"),
        (
            "anthropic",
            "deepseek-v4-flash",
            "sk-ant",
            "https://api.deepseek.com/anthropic",
        ),
    ],
)
def test_autogen_client_settings(monkeypatch, provider, model, key, base):
    family = "ANTHROPIC" if provider == "anthropic" else "OPENAI"
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    if key:
        source = "DEEPSEEK" if provider == "deepseek" else family
        monkeypatch.setenv(f"{source}_API_KEY", key)
    if base:
        monkeypatch.setenv(f"{family}_BASE_URL", base)
    client = "Anthropic" if provider == "anthropic" else "OpenAI"
    with patch(f"agent.byo.autogen.runner.{client}ChatCompletionClient") as ctor:
        result = create_model_client(
            model, provider=provider, reasoning_effort="medium", max_tokens=8192
        )
    ctor.assert_called_once()
    assert result is ctor.return_value
    kwargs = ctor.call_args.kwargs
    assert kwargs["model"] == model and kwargs["api_key"] == (key or "no-key")
    if provider == "openai" and not base:
        assert "base_url" not in kwargs and "model_info" not in kwargs
    else:
        assert kwargs["base_url"] == (base or "https://api.deepseek.com")
        assert kwargs["model_info"]["function_calling"] is True
    if provider == "openai":
        assert kwargs["max_completion_tokens"] == 8192
        assert "max_tokens" not in kwargs
    else:
        assert kwargs["max_tokens"] == 8192
    if provider in ("openai", "custom"):
        assert kwargs["reasoning_effort"] == "medium"
    else:
        assert "reasoning_effort" not in kwargs


def test_mcp_agent_anthropic_settings(monkeypatch, agent_task) -> None:
    agent_task(mcp_servers={})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.deepseek.com/anthropic")
    settings = build_mcp_agent_settings(
        model="deepseek-v4-flash",
        provider="anthropic",
    )

    assert settings.anthropic is not None
    assert settings.anthropic.api_key == "sk-ant"
    assert str(settings.anthropic.base_url).rstrip("/") == (
        "https://api.deepseek.com/anthropic"
    )
    assert settings.anthropic.default_model == "deepseek-v4-flash"


def test_mcp_agent_openai_settings_passes_reasoning_effort(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    settings = _openai_settings_for_provider(
        "gpt-5-mini", "openai", reasoning_effort="low"
    )
    assert settings.reasoning_effort == "low"


def test_mcp_agent_rejects_unsupported_reasoning_effort() -> None:
    with pytest.raises(ValueError, match="byo.mcp_agent reasoning_effort"):
        _openai_settings_for_provider("gpt-5-mini", "openai", reasoning_effort="xhigh")


def test_mcp_agent_deepseek_ignores_reasoning_effort(monkeypatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds")
    settings = _openai_settings_for_provider(
        "deepseek-chat", "deepseek", reasoning_effort="medium"
    )
    # OpenAISettings still has its library default; we simply omit the override.
    assert settings.default_model == "deepseek-chat"
    assert "reasoning_effort" not in settings.model_fields_set


@pytest.mark.parametrize(
    ("effort", "model"), [("low", "deepseek-v4-flash"), ("none", "x")]
)
def test_autogen_anthropic_output_config(monkeypatch, effort, model):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    with patch("agent.byo.autogen.runner.AnthropicChatCompletionClient") as ctor:
        messages = ctor.return_value._client.messages
        original = messages.create
        client = create_model_client(
            "deepseek-v4-flash", provider="anthropic", reasoning_effort=effort
        )

    assert client is ctor.return_value
    messages.create(model=model, messages=[])
    original.assert_called_once()
    if effort == "none":
        assert "output_config" not in original.call_args.kwargs
    else:
        assert original.call_args.kwargs["output_config"] == {"effort": "low"}


def test_mcp_agent_anthropic_request_params_use_output_config(monkeypatch) -> None:
    monkeypatch.setenv("NIKA_LLM_PROVIDER", "anthropic")
    params = build_mcp_request_params(
        model="deepseek-v4-flash",
        max_steps=10,
        reasoning_effort="low",
        provider="anthropic",
    )
    assert params.metadata == {"output_config": {"effort": "low"}}
    assert params.reasoning_effort is None


def test_mcp_agent_request_params_carry_max_tokens() -> None:
    params = build_mcp_request_params(
        model="gpt-5-mini", max_steps=10, max_tokens=8192, provider="openai"
    )
    assert params.maxTokens == 8192
