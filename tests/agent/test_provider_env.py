"""Unit tests for provider credential mapping."""

from __future__ import annotations

import pytest

from nika.agents.provider_env import (
    CUSTOM_UNAUTHENTICATED_API_KEY,
    DEEPSEEK_ANTHROPIC_BASE_URL,
    DEEPSEEK_OPENAI_BASE_URL,
    has_provider_credentials,
    map_provider_credentials,
    validate_provider_for_agent,
)

pytestmark = pytest.mark.unit


def test_validate_provider_rejects_unsupported_combo() -> None:
    with pytest.raises(ValueError, match="not supported"):
        validate_provider_for_agent("cli.claude", "openai")
    with pytest.raises(ValueError, match="not supported"):
        validate_provider_for_agent("cli.codex", "anthropic")


@pytest.mark.parametrize("agent", ["byo.langgraph", "byo.mcp_agent", "byo.autogen"])
def test_anthropic_credentials_for_byo_agents(agent):
    assert validate_provider_for_agent(agent, "anthropic") == "anthropic"
    sources = {
        "ANTHROPIC_API_KEY": "sk-ant",
        "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
    }
    mapped = map_provider_credentials(
        agent_type=agent, provider="anthropic", sources=sources.copy()
    )
    assert sources.items() <= mapped.items()


@pytest.mark.parametrize(
    ("agent_type", "provider", "key"),
    [
        ("byo.mcp_agent", "anthropic", "ANTHROPIC_API_KEY"),
        ("byo.langgraph", "openai", "OPENAI_API_KEY"),
    ],
)
def test_builtin_providers_ignore_custom_base_url(
    agent_type: str, provider: str, key: str
) -> None:
    mapped = map_provider_credentials(
        agent_type=agent_type,
        provider=provider,
        sources={key: "sk-test", "NIKA_CUSTOM_BASE_URL": "https://gateway.example/v1"},
    )
    assert not any(name.endswith("_BASE_URL") for name in mapped)


def test_anthropic_official_omits_base_url() -> None:
    mapped = map_provider_credentials(
        agent_type="cli.claude",
        provider="anthropic",
        sources={"ANTHROPIC_API_KEY": "sk-ant"},
    )
    assert mapped["ANTHROPIC_API_KEY"] == "sk-ant"
    assert "ANTHROPIC_BASE_URL" not in mapped
    assert "OPENAI_API_KEY" not in mapped
    assert "DEEPSEEK_API_KEY" not in mapped


@pytest.mark.parametrize(
    ("agent", "family", "endpoint", "expected"),
    [
        ("byo.langgraph", "OPENAI", None, DEEPSEEK_OPENAI_BASE_URL),
        ("cli.dsh", "OPENAI", "http://lb.example/v1", "http://lb.example/v1"),
        ("cli.claude", "ANTHROPIC", None, DEEPSEEK_ANTHROPIC_BASE_URL),
        (
            "cli.claude",
            "ANTHROPIC",
            "http://gateway.example/v1",
            "http://gateway.example",
        ),
    ],
)
def test_deepseek_uses_agent_protocol(agent, family, endpoint, expected):
    sources = {"DEEPSEEK_API_KEY": "sk-ds"}
    if endpoint:
        sources["DEEPSEEK_BASE_URL"] = endpoint
    mapped = map_provider_credentials(
        agent_type=agent, provider="deepseek", sources=sources
    )
    assert mapped["DEEPSEEK_API_KEY"] == mapped[f"{family}_API_KEY"] == "sk-ds"
    assert mapped[f"{family}_BASE_URL"] == expected
    other = "ANTHROPIC" if family == "OPENAI" else "OPENAI"
    assert f"{other}_API_KEY" not in mapped


def test_process_env_overlays_openai_gateway(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nika.agents.sandbox.config import load_credential_sources

    env_file = tmp_path / ".env"
    env_file.write_text("OPENAI_API_KEY=from-file\n", encoding="utf-8")
    monkeypatch.setenv("OPENAI_API_KEY", "from-proc")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://lb.example/v1")
    sources = load_credential_sources(
        env_file, provider="openai", agent_type="cli.opencode"
    )
    assert sources["OPENAI_API_KEY"] == "from-proc"
    assert sources["OPENAI_BASE_URL"] == "http://lb.example/v1"

    mapped = map_provider_credentials(
        agent_type="cli.opencode", provider="openai", sources=sources
    )
    assert mapped["OPENAI_API_KEY"] == "from-proc"
    assert mapped["OPENAI_BASE_URL"] == "http://lb.example/v1"


@pytest.mark.parametrize(
    ("agent", "url", "key"),
    [
        ("byo.langgraph", "http://localhost:11434/v1", None),
        ("cli.codex", "http://gateway.example:8000/v1", None),
        ("byo.mcp_agent", "https://openrouter.ai/api/v1", "sk-or"),
    ],
)
def test_custom_openai_endpoint(agent, url, key):
    sources = {"NIKA_CUSTOM_BASE_URL": url}
    if key:
        sources["NIKA_CUSTOM_API_KEY"] = key
    mapped = map_provider_credentials(
        agent_type=agent, provider="custom", sources=sources
    )
    assert mapped["OPENAI_BASE_URL"] == mapped["NIKA_CUSTOM_BASE_URL"] == url
    assert mapped["OPENAI_API_KEY"] == (key or CUSTOM_UNAUTHENTICATED_API_KEY)
    if not key:
        assert "NIKA_CUSTOM_API_KEY" not in mapped


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://gateway.example/anthropic", "http://gateway.example/anthropic"),
        ("http://gateway.example:8000/v1", "http://gateway.example:8000"),
    ],
)
def test_custom_anthropic_endpoint(url, expected):
    mapped = map_provider_credentials(
        agent_type="cli.claude",
        provider="custom",
        sources={"NIKA_CUSTOM_BASE_URL": url},
    )
    assert (
        mapped["ANTHROPIC_API_KEY"]
        == mapped["ANTHROPIC_AUTH_TOKEN"]
        == CUSTOM_UNAUTHENTICATED_API_KEY
    )
    assert mapped["ANTHROPIC_BASE_URL"] == expected


def test_unscoped_keys_do_not_authorize_a_provider() -> None:
    sources = {
        "CUSTOM_API_BASE": "http://wrong/v1",
        "CUSTOM_API_KEY": "wrong-custom",
        "ANTHROPIC_AUTH_TOKEN": "wrong-claude",
    }
    for provider, agent in (("custom", "byo.langgraph"), ("anthropic", "cli.claude")):
        assert not has_provider_credentials(provider, sources)
        assert (
            map_provider_credentials(
                agent_type=agent, provider=provider, sources=sources
            )
            == {}
        )
    sources["NIKA_CUSTOM_BASE_URL"] = "http://right/v1"
    mapped = map_provider_credentials(
        agent_type="byo.langgraph", provider="custom", sources=sources
    )
    assert mapped["OPENAI_API_KEY"] == CUSTOM_UNAUTHENTICATED_API_KEY


def test_custom_proxy_uses_scoped_settings(tmp_path, monkeypatch):
    from nika.agents.provider_env import custom_provider_context
    from nika.agents.sandbox.config import load_credential_sources

    env_file = tmp_path / ".env"
    env_file.write_text("NIKA_CUSTOM_BASE_URL=http://file/v1\n")
    monkeypatch.setenv("NIKA_CUSTOM_BASE_URL", "http://host/v1")
    monkeypatch.setenv("NIKA_CUSTOM_MODEL", "host-model")

    def credentials():
        return load_credential_sources(
            env_file, provider="custom", agent_type="cli.codex"
        )

    with custom_provider_context(base_url="http://run/v1", model="run-model"):
        sources = credentials()
        assert sources["OPENAI_BASE_URL"] == "http://run/v1"
        assert sources["NIKA_CUSTOM_MODEL"] == "run-model"
        with custom_provider_context():
            assert "NIKA_CUSTOM_BASE_URL" not in load_credential_sources(
                env_file, provider="", agent_type="cli.codex"
            )
        assert credentials()["OPENAI_BASE_URL"] == "http://run/v1"
    assert credentials()["OPENAI_BASE_URL"] == "http://host/v1"


@pytest.mark.parametrize("agent", ["cli.codex", "cli.claude"])
def test_custom_key_requires_a_custom_endpoint(agent, tmp_path, monkeypatch):
    from nika.agents.provider_env import custom_provider_context
    from nika.agents.sandbox.model_proxy import (
        require_agent_credentials,
        resolve_model_upstream,
    )

    env_file = tmp_path / ".env"
    env_file.write_text(
        "NIKA_CUSTOM_BASE_URL=http://file/v1\nNIKA_CUSTOM_API_KEY=custom-key\n"
    )
    monkeypatch.delenv("NIKA_CUSTOM_API_KEY", raising=False)
    from nika.run_config.schema import RunConfig
    from nika.workflows.benchmark.run_settings import resolve_benchmark_options

    monkeypatch.setattr(
        "nika.agents.sandbox.config.project_credentials_env_file", lambda: env_file
    )
    config = RunConfig.model_validate(
        {"agent": {"type": agent, "provider": "custom", "model": "custom-model"}}
    )
    with pytest.raises(ValueError, match="agent.base_url"):
        resolve_benchmark_options(config)

    with custom_provider_context():
        for resolve in (require_agent_credentials, resolve_model_upstream):
            with pytest.raises(ValueError, match="agent.base_url"):
                resolve(agent_type=agent, provider="custom", env_file=env_file)
    with custom_provider_context(base_url="http://run/v1"):
        upstream = resolve_model_upstream(
            agent_type=agent, provider="custom", env_file=env_file
        )
        assert upstream.url == (
            "http://run" if agent == "cli.claude" else "http://run/v1"
        )
        assert upstream.credential == "custom-key"
