"""Run configuration and CLI workflow contracts."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from nika.agents.sandbox.config import resolve_sandbox_config
from nika.cli.main import app
from nika.config import REPO_ROOT
from nika.run_config.loader import (
    DEFAULT_RUN_CONFIG_REL,
    ENV_RUN_CONFIG,
    export_run_config_env,
    load_run_config,
    merge_cli,
    persist_effective_run_config,
    resolve_run_config_path,
    set_run_config,
)
from nika.run_config.schema import RunConfig

pytestmark = pytest.mark.contract

_RUNNER = CliRunner()


def test_only_the_default_run_config_may_be_missing(tmp_path, monkeypatch) -> None:
    missing = tmp_path / "config/nika.yaml"
    with pytest.raises(FileNotFoundError, match="Run config not found"):
        load_run_config(missing)
    monkeypatch.setenv(ENV_RUN_CONFIG, str(missing))
    with pytest.raises(FileNotFoundError, match="Run config not found"):
        load_run_config()
    result = _RUNNER.invoke(app, ["config", "show", "--run-config", str(missing)])
    assert result.exit_code == 2 and "Run config not found" in result.output

    # The CLI exports the default path to its workers, so it stays optional there.
    monkeypatch.setattr("nika.config.REPO_ROOT", tmp_path)
    cfg = load_run_config()
    assert cfg.agent.type == "byo.langgraph"
    assert cfg.agent.max_steps == 20
    assert cfg.agent.enable_skills is True
    assert cfg.benchmark.case_timeout_sec == 2400

    # An explicit path must exist even when it resolves to config/nika.yaml.
    with pytest.raises(FileNotFoundError, match="Run config not found"):
        load_run_config("config/nika.yaml")
    with pytest.raises(FileNotFoundError, match="Run config not found"):
        load_run_config(missing)
    result = _RUNNER.invoke(app, ["config", "show", "--run-config", "config/nika.yaml"])
    assert result.exit_code == 2 and "Run config not found" in result.output
    result = _RUNNER.invoke(app, ["benchmark", "list", "--run-config", str(missing)])
    assert result.exit_code == 2 and "Run config not found" in result.output
    # Inherited default NIKA_RUN_CONFIG without explicit flag still falls back to defaults.
    result = _RUNNER.invoke(app, ["config", "show"])
    assert result.exit_code == 0


@pytest.mark.parametrize(
    ("sandbox", "override", "backend", "url"),
    [
        ({}, None, "e2b", "http://127.0.0.1:8800"),
        ({"url": ""}, None, "e2b", "http://127.0.0.1:8800"),
        ({"url": "http://127.0.0.1:9900"}, None, "e2b", "http://127.0.0.1:9900"),
        ({"backend": "sbx"}, None, "sbx", None),
        ({"backend": "e2b"}, None, "e2b", None),
        ({}, "sbx", "sbx", None),
        ({}, "e2b", "e2b", None),
    ],
)
def test_sandbox_selection_survives_worker_config(
    monkeypatch, sandbox, override, backend, url
) -> None:
    monkeypatch.delenv(ENV_RUN_CONFIG, raising=False)
    cfg = RunConfig.model_validate({"nika": {"sandbox": sandbox}})
    effective = persist_effective_run_config(merge_cli(cfg, sandbox_backend=override))
    set_run_config(load_run_config(effective))
    resolved = resolve_sandbox_config()
    assert (resolved.backend, resolved.url) == (backend, url)


def test_image_preparation_skips_implicit_agentenv(monkeypatch) -> None:
    from nika.agents.sandbox import backend

    def prepare(agent_types):
        assert agent_types == ["byo.langgraph"]
        return ["template"]

    monkeypatch.setattr(backend, "prepare_sandbox_templates", prepare)
    set_run_config(RunConfig())
    assert backend.prepare_configured_sandbox_templates() == []
    set_run_config(merge_cli(RunConfig(), sandbox_backend="sbx"))
    assert backend.prepare_configured_sandbox_templates() == ["template"]


def test_resolve_run_config_path_relative_and_absolute(tmp_path: Path) -> None:
    abs_path = (tmp_path / "nika.yaml").resolve()
    assert resolve_run_config_path(abs_path) == abs_path
    assert (
        resolve_run_config_path("config/nika.yaml")
        == (REPO_ROOT / "config" / "nika.yaml").resolve()
    )


def test_resolve_run_config_path_blank_and_home(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv(ENV_RUN_CONFIG, raising=False)
    default = (REPO_ROOT / DEFAULT_RUN_CONFIG_REL).resolve()
    assert resolve_run_config_path("") == default
    assert resolve_run_config_path("   ") == default

    home_cfg = tmp_path / "home-nika.yaml"
    home_cfg.write_text("agent: {}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert resolve_run_config_path("~/home-nika.yaml") == home_cfg.resolve()


def test_export_run_config_env_sets_absolute(monkeypatch, tmp_path: Path) -> None:
    target = tmp_path / "custom.yaml"
    target.write_text("agent: {}\n", encoding="utf-8")
    monkeypatch.delenv(ENV_RUN_CONFIG, raising=False)
    exported = export_run_config_env(target)
    assert exported == target.resolve()
    assert Path(os.environ[ENV_RUN_CONFIG]).resolve() == exported

    monkeypatch.setenv(ENV_RUN_CONFIG, "")
    exported_default = export_run_config_env("")
    assert exported_default == (REPO_ROOT / DEFAULT_RUN_CONFIG_REL).resolve()
    assert Path(os.environ[ENV_RUN_CONFIG]).resolve() == exported_default


def test_static_validation_yaml_rejects_unknown_keys() -> None:
    cfg = RunConfig.model_validate({"nika": {"static_validation": {"enabled": True}}})
    assert cfg.nika.static_validation.enabled is True
    with pytest.raises(ValidationError, match="verifiers"):
        RunConfig.model_validate(
            {"nika": {"static_validation": {"verifiers": ["batfish"]}}}
        )


def test_runtime_validation_defaults_are_light() -> None:
    cfg = RunConfig()
    assert cfg.nika.runtime_validation.depth == "light"
    assert cfg.nika.runtime_validation.failure_effect is False
    assert cfg.nika.static_validation.enabled is False


def test_lab_containerlab_max_workers_default_and_bounds() -> None:
    assert RunConfig().nika.lab.containerlab_max_workers == 2
    cfg = RunConfig.model_validate({"nika": {"lab": {"containerlab_max_workers": 1}}})
    assert cfg.nika.lab.containerlab_max_workers == 1
    with pytest.raises(ValidationError, match="must be >= 1"):
        RunConfig.model_validate({"nika": {"lab": {"containerlab_max_workers": 0}}})


def test_agent_max_tokens_default_and_bounds() -> None:
    assert RunConfig().agent.max_tokens == 8192
    assert RunConfig.model_validate({"agent": {"max_tokens": 1}}).agent.max_tokens == 1
    with pytest.raises(ValidationError, match="agent.max_tokens must be >= 1"):
        RunConfig.model_validate({"agent": {"max_tokens": 0}})


def test_runtime_validation_rejects_invalid_depth() -> None:
    with pytest.raises(ValidationError):
        RunConfig.model_validate({"nika": {"runtime_validation": {"depth": "medium"}}})


def test_runtime_validation_accepts_full_and_failure_effect() -> None:
    cfg = RunConfig.model_validate(
        {
            "nika": {
                "runtime_validation": {"depth": "full", "failure_effect": True},
            }
        }
    )
    assert cfg.nika.runtime_validation.depth == "full"
    assert cfg.nika.runtime_validation.failure_effect is True


def test_load_and_merge_cli(tmp_path: Path) -> None:
    path = tmp_path / "nika.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "agent": {
                    "type": "cli.claude",
                    "provider": "deepseek",
                    "max_steps": 10,
                    "model": "deepseek-v4-flash",
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = load_run_config(path)
    merged = merge_cli(cfg, max_steps=30, model="override-model")
    assert merged.agent.max_steps == 30
    assert merged.agent.model == "override-model"
    assert merged.agent.provider == "deepseek"


def test_merge_cli_base_url_overrides_yaml(tmp_path: Path) -> None:
    path = tmp_path / "nika.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "agent": {
                    "provider": "custom",
                    "base_url": "http://yaml-endpoint/v1",
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = load_run_config(path)
    merged = merge_cli(cfg, base_url="http://cli-endpoint/v1")
    assert merged.agent.base_url == "http://cli-endpoint/v1"
    snapshot = persist_effective_run_config(merged)
    reloaded = load_run_config(snapshot)
    assert reloaded.agent.base_url == "http://cli-endpoint/v1"


def test_config_set_writes_sparse_yaml(tmp_path: Path) -> None:
    out_path = tmp_path / "nika.yaml"
    out_path.write_text(
        yaml.safe_dump({"agent": {"type": "byo.langgraph"}}),
        encoding="utf-8",
    )
    result = _RUNNER.invoke(
        app,
        [
            "config",
            "set",
            "agent.provider=custom",
            "agent.model=qwen2.5:7b",
            "agent.base_url=http://localhost:11434/v1",
            "--run-config",
            str(out_path),
        ],
    )
    assert result.exit_code == 0, result.output
    data = yaml.safe_load(out_path.read_text(encoding="utf-8"))
    assert data["agent"]["type"] == "byo.langgraph"
    assert data["agent"]["provider"] == "custom"
    assert data["agent"]["model"] == "qwen2.5:7b"
    assert data["agent"]["base_url"] == "http://localhost:11434/v1"
    loaded = load_run_config(out_path)
    assert loaded.agent.base_url == "http://localhost:11434/v1"
    assert loaded.agent.model == "qwen2.5:7b"


def test_config_set_overwrites_in_place_and_keeps_comments(tmp_path: Path) -> None:
    out_path = tmp_path / "nika.yaml"
    out_path.write_text(
        "# header\nagent:\n  # pick a model\n  model: old\n"
        "nika:\n  lab:\n    # retries\n    deploy_attempts: 3\n",
        encoding="utf-8",
    )
    result = _RUNNER.invoke(
        app,
        [
            "config",
            "set",
            "agent.model=new",
            "nika.lab.deploy_attempts=9",
            "benchmark.batch_size=4",
            "--run-config",
            str(out_path),
        ],
    )
    assert result.exit_code == 0, result.output
    text = out_path.read_text(encoding="utf-8")
    assert text.count("#") == 3
    assert "  model: new\n" in text
    cfg = load_run_config(out_path)
    assert cfg.nika.lab.deploy_attempts == 9
    assert cfg.benchmark.batch_size == 4


def test_config_set_rejects_unknown_key(tmp_path: Path) -> None:
    out_path = tmp_path / "nika.yaml"
    result = _RUNNER.invoke(
        app,
        [
            "config",
            "set",
            "agent.bogus=9",
            "--run-config",
            str(out_path),
        ],
    )
    assert result.exit_code != 0
    assert "Unknown key" in result.output
    assert not out_path.exists()


def test_config_set_rejects_invalid_provider(tmp_path: Path) -> None:
    out_path = tmp_path / "nika.yaml"
    out_path.write_text(
        yaml.safe_dump(
            {
                "agent": {"type": "cli.claude", "provider": "anthropic"},
            }
        ),
        encoding="utf-8",
    )
    result = _RUNNER.invoke(
        app,
        [
            "config",
            "set",
            "agent.provider=openai",
            "--run-config",
            str(out_path),
        ],
    )
    assert result.exit_code != 0
    assert "Invalid configuration" in result.output


def test_example_yaml_loads() -> None:
    """Tracked template must parse; agent blocks may be commented (defaults apply)."""
    path = REPO_ROOT / "config" / "nika.example.yaml"
    cfg = load_run_config(path)
    assert cfg.nika.result_dir == "results"
    assert cfg.agent.type == "byo.langgraph"
    assert cfg.agent.provider == "deepseek"
    assert cfg.agent.model == "deepseek-v4-flash"


def test_provider_validation_via_schema() -> None:
    with pytest.raises(ValueError, match="not supported"):
        RunConfig.model_validate(
            {"agent": {"type": "cli.claude", "provider": "openai"}}
        )


@pytest.mark.parametrize(
    ("name", "yaml_text", "expected"),
    [
        (
            "langgraph-deepseek.yaml",
            """
agent:
  type: byo.langgraph
  provider: deepseek
  model: deepseek-v4-flash
  max_steps: 20
  reasoning_effort: medium
""",
            {
                "type": "byo.langgraph",
                "provider": "deepseek",
                "model": "deepseek-v4-flash",
                "max_steps": 20,
                "reasoning_effort": "medium",
                "base_url": None,
            },
        ),
        (
            "codex-gptmini.yaml",
            """
agent:
  type: cli.codex
  provider: openai
  model: gpt-5-mini
  reasoning_effort: medium
""",
            {
                "type": "cli.codex",
                "provider": "openai",
                "model": "gpt-5-mini",
                "max_steps": 20,
                "reasoning_effort": "medium",
                "base_url": None,
            },
        ),
        (
            "claude-haiku.yaml",
            """
agent:
  type: cli.claude
  provider: anthropic
  model: claude-haiku-4-5
""",
            {
                "type": "cli.claude",
                "provider": "anthropic",
                "model": "claude-haiku-4-5",
                "max_steps": 20,
                "reasoning_effort": None,
                "base_url": None,
            },
        ),
        (
            "claude-sdk-deepseek.yaml",
            """
agent:
  type: sdk.claude_sdk
  provider: deepseek
  model: deepseek-v4-flash
  max_steps: 20
""",
            {
                "type": "sdk.claude_sdk",
                "provider": "deepseek",
                "model": "deepseek-v4-flash",
                "max_steps": 20,
                "reasoning_effort": None,
                "base_url": None,
            },
        ),
        (
            "custom-openrouter.yaml",
            """
agent:
  type: byo.langgraph
  provider: custom
  model: deepseek/deepseek-v4-flash
  max_steps: 20
  base_url: https://openrouter.ai/api/v1
""",
            {
                "type": "byo.langgraph",
                "provider": "custom",
                "model": "deepseek/deepseek-v4-flash",
                "max_steps": 20,
                "reasoning_effort": None,
                "base_url": "https://openrouter.ai/api/v1",
            },
        ),
    ],
)
def test_profile_yaml_loads(
    tmp_path: Path, name: str, yaml_text: str, expected: dict
) -> None:
    path = tmp_path / name
    path.write_text(yaml_text.strip() + "\n", encoding="utf-8")
    cfg = load_run_config(path)
    assert cfg.agent.type == expected["type"]
    assert cfg.agent.provider == expected["provider"]
    assert cfg.agent.model == expected["model"]
    assert cfg.agent.max_steps == expected["max_steps"]
    assert cfg.agent.reasoning_effort == expected["reasoning_effort"]
    assert cfg.agent.base_url == expected["base_url"]


@pytest.mark.parametrize(
    "settings",
    [
        {"agent": {"unknown_key": "value"}},
        {"agent": {"custom": {"other_key": "value"}}},
        {"nika": {"unknown_section": {}}},
        {"nika": {"mcp": {"unknown_mcp_key": 0}}},
    ],
)
def test_unknown_settings_are_rejected(settings):
    with pytest.raises(ValidationError):
        RunConfig.model_validate(settings)


def test_deprecated_run_config_keys_warn_and_load() -> None:
    with pytest.warns(UserWarning, match=r"agent\.custom\.base_url"):
        cfg = RunConfig.model_validate(
            {"agent": {"custom": {"base_url": "http://localhost:8000/v1"}}}
        )
    assert cfg.agent.base_url == "http://localhost:8000/v1"

    # Explicit agent.base_url takes precedence over the deprecated alias.
    with pytest.warns(UserWarning, match=r"agent\.custom\.base_url"):
        cfg = RunConfig.model_validate(
            {
                "agent": {
                    "base_url": "http://localhost:9000/v1",
                    "custom": {"base_url": "http://localhost:8000/v1"},
                }
            }
        )
    assert cfg.agent.base_url == "http://localhost:9000/v1"

    with pytest.raises(ValidationError, match="agent.custom must be a mapping"):
        RunConfig.model_validate({"agent": {"custom": "http://localhost:8000/v1"}})

    with pytest.warns(UserWarning, match=r"nika\.observability"):
        RunConfig.model_validate(
            {"nika": {"observability": {"langfuse_enabled": True}}}
        )

    with pytest.warns(UserWarning, match=r"nika\.telemetry"):
        RunConfig.model_validate({"nika": {"telemetry": {}}})

    with pytest.warns(UserWarning, match=r"nika\.mcp\.tool_output_max_chars"):
        RunConfig.model_validate({"nika": {"mcp": {"tool_output_max_chars": 0}}})


def test_profile_cli_config_show_accepts_run_config(tmp_path: Path) -> None:
    path = tmp_path / "codex-gptmini.yaml"
    path.write_text(
        "agent:\n  type: cli.codex\n  provider: openai\n  model: gpt-5-mini\n"
        "  reasoning_effort: medium\n",
        encoding="utf-8",
    )
    result = _RUNNER.invoke(app, ["config", "show", "--run-config", str(path)])
    assert result.exit_code == 0, result.output
    assert "cli.codex" in result.output
    assert "gpt-5-mini" in result.output


def test_profile_merge_cli_base_url_and_model(tmp_path: Path) -> None:
    path = tmp_path / "custom-openrouter.yaml"
    path.write_text(
        "agent:\n  type: byo.langgraph\n  provider: custom\n"
        "  model: deepseek/deepseek-v4-flash\n  max_steps: 20\n"
        "  base_url: https://openrouter.ai/api/v1\n",
        encoding="utf-8",
    )
    cfg = load_run_config(path)
    merged = merge_cli(
        cfg,
        model="other/model",
        base_url="http://localhost:11434/v1",
        reasoning_effort="low",
    )
    assert merged.agent.model == "other/model"
    assert merged.agent.base_url == "http://localhost:11434/v1"
    assert merged.agent.reasoning_effort == "low"
    assert merged.agent.provider == "custom"


def test_profile_config_set_on_profile(tmp_path: Path) -> None:
    path = tmp_path / "langgraph-deepseek.yaml"
    path.write_text(
        "agent:\n  type: byo.langgraph\n  provider: deepseek\n"
        "  model: deepseek-v4-flash\n  max_steps: 20\n",
        encoding="utf-8",
    )
    result = _RUNNER.invoke(
        app,
        [
            "config",
            "set",
            "agent.type=cli.codex",
            "agent.provider=openai",
            "agent.model=gpt-5-mini",
            "agent.reasoning_effort=medium",
            "--run-config",
            str(path),
        ],
    )
    assert result.exit_code == 0, result.output
    cfg = load_run_config(path)
    assert cfg.agent.type == "cli.codex"
    assert cfg.agent.provider == "openai"
    assert cfg.agent.model == "gpt-5-mini"
    assert cfg.agent.reasoning_effort == "medium"


def test_agent_sampling_defaults_unset_and_bounds() -> None:
    assert RunConfig().agent.sampling_params() == {}
    cfg = RunConfig.model_validate({"agent": {"temperature": 0, "seed": 1}})
    assert cfg.agent.sampling_params() == {"temperature": 0, "seed": 1}
    with pytest.raises(ValidationError, match="agent.top_p"):
        RunConfig.model_validate({"agent": {"top_p": 0}})
    with pytest.raises(ValidationError, match="agent.temperature"):
        RunConfig.model_validate({"agent": {"temperature": -1}})


def test_run_config_rejects_nonfinite_floats_bad_memory_and_unknown_literals() -> None:
    for bad_float in (float("inf"), float("-inf"), float("nan")):
        with pytest.raises(ValidationError):
            RunConfig.model_validate({"agent": {"temperature": bad_float}})
        with pytest.raises(ValidationError):
            RunConfig.model_validate({"agent": {"top_p": bad_float}})
    for bad_mem in ("", "0g", "abc", "-4g", "4xb"):
        with pytest.raises(ValidationError):
            RunConfig.model_validate({"nika": {"sandbox": {"memory": bad_mem}}})
    assert (
        RunConfig.model_validate(
            {"nika": {"sandbox": {"memory": "512MiB"}}}
        ).nika.sandbox.memory
        == "512MiB"
    )
    with pytest.raises(ValidationError):
        RunConfig.model_validate({"nika": {"judge": {"provider": "unknown"}}})
    with pytest.raises(ValidationError):
        RunConfig.model_validate({"nika": {"k8s": {"access": "invalid"}}})
    assert (
        RunConfig.model_validate(
            {"agent": {"reasoning_effort": "max"}}
        ).agent.reasoning_effort
        == "max"
    )
    with pytest.raises(ValidationError):
        RunConfig.model_validate({"agent": {"reasoning_effort": "extreme"}})


@pytest.mark.parametrize("document", ["false", "0", "[]", '""'])
def test_yaml_non_mapping(tmp_path, document):
    path = tmp_path / "config.yaml"
    path.write_text(document)
    with pytest.raises(ValueError, match="mapping"):
        load_run_config(path)
    path.write_text("")
    assert load_run_config(path).nika.result_dir == "results"


def test_explicit_provider_typo():
    from nika.run_config.loader import merge_cli

    cfg = RunConfig()
    for agent in (None, cfg.agent.type, "cli.claude"):
        with pytest.raises(ValueError, match="opneai"):
            merge_cli(cfg, agent_type=agent, llm_provider="opneai")
    assert merge_cli(cfg, agent_type="cli.claude").agent.provider == "anthropic"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_durations(value):
    from nika.run_config.schema import AgentLlmSettings, LabSettings, McpSettings

    for settings, key in [
        (LabSettings, "ready_max_wait_sec"),
        (McpSettings, "read_timeout_sec"),
        (AgentLlmSettings, "timeout_sec"),
    ]:
        with pytest.raises(ValueError):
            settings.model_validate({key: value})
