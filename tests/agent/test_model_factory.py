"""Unit tests for LangChain model factory provider wiring."""

from __future__ import annotations

from unittest.mock import patch

import pytest

import agent.llm.model_factory as model_factory
from agent.llm.model_factory import load_model

pytestmark = pytest.mark.unit


@pytest.fixture
def model_kwargs(agent_task, monkeypatch):
    """Capture the provider constructor reached through the task's model factory."""
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds")
    constructors = {
        "anthropic": "langchain_anthropic.ChatAnthropic",
        "deepseek": "langchain_deepseek.ChatDeepSeek",
        "openai": "agent.llm.model_factory.ReasoningChatOpenAI",
        "custom": "agent.llm.model_factory.ReasoningChatOpenAI",
    }

    def load(provider, model, *, sampling=None, **options):
        agent_task(llm=sampling or {})
        if provider == "custom":
            monkeypatch.setenv("OPENAI_BASE_URL", "http://example:8000/v1")
        with patch(constructors[provider]) as ctor:
            client = load_model(llm_provider=provider, model=model, **options)
        ctor.assert_called_once()
        assert client is ctor.return_value
        if provider in ("custom", "openai") and "max_retries" in options:
            # The factory logs retries itself and disables client-side retries.
            assert ctor.call_args.kwargs["max_retries"] == 0
            assert client._attempt_retries == options["max_retries"]
        return ctor.call_args.kwargs

    return load


def test_provider_chat_classes_are_lazily_imported() -> None:
    assert not hasattr(model_factory, "ChatAnthropic")
    assert not hasattr(model_factory, "ChatDeepSeek")


@pytest.mark.parametrize(
    ("model", "url"),
    [
        ("deepseek-v4-flash", "https://api.deepseek.com/anthropic"),
        ("claude-haiku-4-5", ""),
    ],
    ids=["gateway", "default"],
)
def test_anthropic_endpoint(model_kwargs, monkeypatch, model, url):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
    kwargs = model_kwargs("anthropic", model)
    assert kwargs["model"] == model
    assert kwargs["api_key"] == "sk-ant"
    assert kwargs["base_url"] == (url or None)
    assert "default_request_timeout" in kwargs
    assert "max_retries" in kwargs
    assert "reasoning_effort" not in kwargs


@pytest.mark.parametrize(
    ("provider", "token_model", "reasoning_model", "effort"),
    [
        ("openai", "gpt-5-mini", "gpt-5.6", "medium"),
        ("anthropic", "claude-opus-4-6", "claude-opus-4-6", "high"),
        ("deepseek", "deepseek-chat", "deepseek-chat", "medium"),
    ],
    ids=["openai", "anthropic", "deepseek"],
)
def test_native_token_limit_and_reasoning_effort(
    model_kwargs, provider, token_model, reasoning_model, effort
):
    assert model_kwargs(provider, token_model, max_tokens=8192)["max_tokens"] == 8192
    options = {"max_retries": 2} if provider == "openai" else {}
    kwargs = model_kwargs(provider, reasoning_model, reasoning_effort=effort, **options)
    if provider == "openai":
        assert kwargs["model_name"] == reasoning_model
    if provider == "deepseek":
        assert "reasoning_effort" not in kwargs
    else:
        assert kwargs["reasoning_effort"] == effort


def test_openai_omits_unset_options(model_kwargs):
    kwargs = model_kwargs("openai", "gpt-5-mini")
    assert "reasoning_effort" not in kwargs
    assert "max_tokens" not in kwargs
    assert kwargs["max_retries"] == 0


@pytest.mark.parametrize(
    ("options", "body"),
    [
        ({"reasoning_effort": "none"}, None),
        ({"reasoning_effort": "xhigh", "max_retries": 3}, {}),
        ({"reasoning_effort": "low", "max_retries": 3}, {"reasoning_effort": "low"}),
        (
            {"reasoning_effort": "low", "max_tokens": 8192},
            {"reasoning_effort": "low", "max_tokens": 8192},
        ),
    ],
    ids=["disabled", "unsupported-effort", "low", "low-with-token-limit"],
)
def test_custom_request_body(model_kwargs, options, body):
    kwargs = model_kwargs("custom", "qwen", **options)
    assert "reasoning_effort" not in kwargs
    assert "max_tokens" not in kwargs
    if body is None:
        assert "extra_body" not in kwargs
    else:
        assert kwargs["extra_body"] == {
            "chat_template_kwargs": {"enable_thinking": True},
            **body,
        }


@pytest.mark.parametrize(
    "sampling",
    [{}, {"temperature": 0.6, "top_p": 0.95, "seed": 7}],
    ids=["default", "configured"],
)
def test_custom_sampling(model_kwargs, sampling):
    kwargs = model_kwargs("custom", "qwen", sampling=sampling)
    actual = {
        key: kwargs[key] for key in ("temperature", "top_p", "seed") if key in kwargs
    }
    assert actual == sampling


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint_source", ["argument", "environment"])
async def test_deepseek_clients_use_model_proxy(
    agent_task, monkeypatch: pytest.MonkeyPatch, endpoint_source: str
) -> None:
    agent_task()
    proxy_url = "http://127.0.0.1:54321/"
    monkeypatch.setenv("OPENAI_BASE_URL", proxy_url)
    model = load_model(
        llm_provider="deepseek",
        model="deepseek-flash",
        api_key="proxy-token",
        base_url=proxy_url if endpoint_source == "argument" else None,
    )
    try:
        assert str(model.root_client.base_url) == proxy_url
        assert str(model.root_async_client.base_url) == proxy_url
    finally:
        model.root_client.close()
        await model.root_async_client.close()


def test_load_model_rejects_unknown_provider(agent_task) -> None:
    agent_task()
    with pytest.raises(ValueError, match="Unsupported llm provider"):
        load_model(llm_provider="nope", model="x")


@pytest.mark.asyncio
async def test_streamed_reasoning_chunks_keep_whitespace() -> None:
    from langchain_core.messages import AIMessageChunk

    model = model_factory.ReasoningChatOpenAI(model="x", api_key="k")
    try:
        merged = None
        for text in ("Check", " the", " "):
            delta = {"role": "assistant", "reasoning": text}
            chunk = model._convert_chunk_to_generation_chunk(
                {"choices": [{"index": 0, "delta": delta}]},
                AIMessageChunk,
                None,
            )
            merged = chunk if merged is None else merged + chunk
        assert merged.message.additional_kwargs["reasoning_content"] == "Check the "
    finally:
        model.root_client.close()
        await model.root_async_client.close()


def test_mcp_agent_request_params_sampling() -> None:
    from agent.byo.mcp_agent.config import build_mcp_request_params

    params = build_mcp_request_params(model="m", max_steps=3, provider="custom")
    assert params.metadata is None

    sampling = {"temperature": 0.6, "seed": 7}
    params = build_mcp_request_params(
        model="m", max_steps=3, provider="custom", sampling=sampling
    )
    assert params.metadata == {"temperature": 0.6, "seed": 7}
    params = build_mcp_request_params(
        model="m", max_steps=3, provider="anthropic", sampling=sampling
    )
    assert params.metadata == {"temperature": 0.6}


def test_resolve_sampling_records_effective_settings() -> None:
    from nika.agents.config import resolve_sampling
    from nika.run_config.schema import RunConfig

    default = RunConfig()
    assert resolve_sampling("byo.langgraph", config=default) == "server default"
    assert resolve_sampling("cli.claude", config=default) is None
    tuned = RunConfig.model_validate({"agent": {"top_p": 0.9}})
    assert resolve_sampling("byo.mcp_agent", config=tuned) == {"top_p": 0.9}
