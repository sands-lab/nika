"""Agents developed outside NIKA: manifest contract, registration, and resolution."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from typer.testing import CliRunner

import agent
from agent.runtime.contract import REPORT_FILENAME, RUNTIME_ENV_FILENAME
from nika.agents.plugins import ENV_AGENTS_FILE, AgentManifest, read_registered_agents
from nika.agents.provider_env import map_provider_credentials
from nika.agents.registry import get_agent_spec
from nika.agents.sandbox.manager import SandboxManager, SandboxSession
from nika.cli.main import app

pytestmark = pytest.mark.unit

_AGENT_SOURCE = """
from agent.base import DiagnosisAgent
from agent.utils.mcp_client import session_mcp_config
from some_framework import Investigator


class ExternalAgent(DiagnosisAgent):
    def __init__(self, **settings):
        assert set(settings) == {
            "session_id", "model", "llm_provider", "max_steps",
            "reasoning_effort", "max_tokens", "stream_output",
        }
        super().__init__(**settings)

    async def diagnose(self, task_description):
        self.investigator = Investigator()
        return await self.investigator.run(task_description, self.diagnosis_mcp_config())

    async def submit(self, diagnosis_report, context):
        assert not hasattr(self, "investigator")
        assert diagnosis_report == context["diagnosis_report"]
        assert set(session_mcp_config("submission")) == {"task_mcp_server"}
        return "ok"
"""

_MANIFEST = """
id: ext-agent
class: ext_agent_pkg.agent:ExternalAgent
providers: [anthropic, custom]
credential_family: anthropic
sandbox:
  install: [some-framework==1.2]
  egress: [api.example.com]
"""


@pytest.fixture
def agent_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # src layout; `nika agent add` must find the package without installing it.
    project = tmp_path / "ext-agent"
    package = project / "src" / "ext_agent_pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "agent.py").write_text(_AGENT_SOURCE, encoding="utf-8")
    (project / "nika-agent.yaml").write_text(_MANIFEST, encoding="utf-8")
    monkeypatch.setenv(ENV_AGENTS_FILE, str(tmp_path / "agents.yaml"))
    monkeypatch.setattr(sys, "path", list(sys.path))
    yield project
    sys.modules.pop("ext_agent_pkg.agent", None)
    sys.modules.pop("ext_agent_pkg", None)


def test_add_list_run_remove_external_agent(
    agent_project: Path, agent_task, monkeypatch
) -> None:
    runner = CliRunner()

    # Its framework is not installed for NIKA: the agent runs in its sandbox.
    added = runner.invoke(app, ["agent", "add", str(agent_project)])
    assert added.exit_code == 0, added.output
    assert "some-framework==1.2" in added.output
    assert read_registered_agents() == {"ext-agent": {"path": str(agent_project)}}

    listed = runner.invoke(app, ["agent", "list"])
    assert "ext-agent" in listed.output
    assert "sandbox: shell" in listed.output

    spec = get_agent_spec("ext-agent")
    assert spec.source == "user"
    assert spec.template == "shell"
    assert spec.packages == ("some-framework==1.2",)
    assert spec.egress == ("api.example.com",)
    assert spec.import_root == str(agent_project / "src")
    # credential_family routes custom endpoints to Anthropic-style env vars.
    env = map_provider_credentials(
        agent_type="ext-agent",
        provider="custom",
        sources={
            "NIKA_CUSTOM_BASE_URL": "http://gw:8000/v1",
            "NIKA_CUSTOM_API_KEY": "k",
        },
    )
    assert env["ANTHROPIC_BASE_URL"] == "http://gw:8000"
    with pytest.raises(ValueError, match="not supported for agent"):
        map_provider_credentials(agent_type="ext-agent", provider="openai", sources={})

    from nika import RunConfig
    from nika.agents.config import resolve_llm_provider
    from nika.agents.provider_env import agent_providers
    from nika.run_config.loader import merge_cli

    # A config can travel to a different host. Only the launching host
    # resolves an installed project's provider restrictions.
    cfg = RunConfig.model_validate(
        {"agent": {"type": "ext-agent", "provider": "openai"}}
    )
    with pytest.raises(ValueError, match="not supported for agent"):
        resolve_llm_provider(agent_type=cfg.agent.type, config=cfg)
    with pytest.raises(ValueError, match="not supported for agent"):
        merge_cli(
            RunConfig(),
            agent_type="ext-agent",
            llm_provider="openai",
            provider_lookup=agent_providers,
        )
    switched = merge_cli(
        RunConfig(), agent_type="ext-agent", provider_lookup=agent_providers
    )
    assert switched.agent.provider == "anthropic"

    from nika.tui.data import load_profile

    profile = agent_project.parent / "incompatible.yaml"
    profile.write_text("agent: {type: ext-agent, provider: openai}\n")
    with pytest.raises(ValueError, match="not supported for agent"):
        load_profile(profile)

    # Only the worker has the harness dependency. Run the actual phase entry point.
    prompt = "Investigate branch connectivity.\n"
    workspace = agent_task(agent_class=spec.class_path, task_description=prompt)
    (workspace / RUNTIME_ENV_FILENAME).write_text(
        json.dumps({"PYTHONPATH": spec.import_root})
    )
    (workspace / "some_framework.py").write_text(
        "class Investigator:\n"
        "    async def run(self, prompt, servers):\n"
        "        return prompt + ','.join(sorted(servers))\n"
    )
    # Exercise the host's phase handoff with local subprocesses sharing the
    # workspace. The harness still runs in a fresh interpreter for each phase.
    phases = []

    def run_step(*, phase, **kwargs):
        phases.append(phase)
        subprocess.run(
            [sys.executable, "-S", "-m", "agent.runtime", phase],
            # Keep third-party packages off the path, as in the minimal SDK.
            env={
                **os.environ,
                "PYTHONPATH": str(Path(agent.__file__).resolve().parents[1]),
            },
            cwd=workspace,
            check=True,
            timeout=30,
        )
        return False

    frozen = Mock(
        side_effect=lambda sid, report: {
            "diagnosis_report": report,
            "fault_ontology": [],
            "resources": [],
        }
    )
    monkeypatch.setattr("nika.agents.mcp_config.begin_submission_mcp_phase", frozen)
    manager = SandboxManager.__new__(SandboxManager)
    manager.backend = Mock()
    manager._run_step = run_step
    manager._run_in_sandbox(
        sandbox_session=SandboxSession("local", workspace, 0, agent_session_id="sess"),
        session=SimpleNamespace(session_id="host", session_dir=str(agent_project)),
        stream_output=False,
        timeout_sec=60,
    )
    assert phases == ["diagnosis", "submission"]
    frozen.assert_called_once_with("sess", prompt + "kathara_base_mcp_server")
    report = json.loads((workspace / REPORT_FILENAME).read_text())
    assert report["report"] == prompt + "kathara_base_mcp_server"

    removed = runner.invoke(app, ["agent", "remove", "ext-agent"])
    assert removed.exit_code == 0, removed.output
    assert read_registered_agents() == {}


def test_ctrl_c_interrupts_a_blocking_diagnosis(tmp_path: Path) -> None:
    def run_step(**kwargs):
        # Exercise the active handler without signalling the test process.
        handler = signal.getsignal(signal.SIGINT)
        assert callable(handler)
        handler(signal.SIGINT, None)
        pytest.fail("diagnosis continued after Ctrl+C")

    manager = SandboxManager.__new__(SandboxManager)
    manager._run_step = run_step
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with pytest.raises(KeyboardInterrupt):
            manager._run_in_sandbox(
                sandbox_session=SandboxSession(
                    "local", tmp_path, 0, agent_session_id="sess"
                ),
                session=SimpleNamespace(session_id="host"),
                stream_output=False,
                timeout_sec=60,
            )
    finally:
        signal.signal(signal.SIGINT, previous)


def test_import_path_runs_without_registration(agent_project: Path) -> None:
    (agent_project / "pyproject.toml").write_text(
        '[project]\nname = "ext-agent"\nversion = "0"\n'
        'dependencies = ["some-framework==1.2"]\n',
        encoding="utf-8",
    )
    sys.path.insert(0, str(agent_project / "src"))
    spec = get_agent_spec("ext_agent_pkg.agent:ExternalAgent")
    assert spec.source == "import path"
    assert spec.template == "shell"
    assert spec.import_root == str(agent_project / "src")
    # The project's own dependencies are installed in its sandbox.
    assert spec.packages == ("some-framework==1.2",)
    for missing in (
        "ext_agent_pkg.agent:Unknown",
        "ext_agent_pkg.missing:ExternalAgent",
    ):
        with pytest.raises(ValueError, match="Cannot find"):
            get_agent_spec(missing)


def test_failed_add_preserves_registered_project(agent_project: Path) -> None:
    runner = CliRunner()
    registry = Path(os.environ[ENV_AGENTS_FILE])
    assert runner.invoke(app, ["agent", "add", str(agent_project)]).exit_code == 0
    original = registry.read_bytes()

    project = agent_project.parent / "replacement"
    project.mkdir()
    add = ["agent", "add", str(project)]
    manifest = project / "nika-agent.yaml"
    for entry in ("agent", "results.adapter"):
        path = project.joinpath(*entry.split(".")).with_suffix(".py")
        path.parent.mkdir(exist_ok=True)
        path.write_text("class Agent: pass")
        manifest.write_text(f"id: ext-agent\nclass: {entry}:Agent\n")
        assert runner.invoke(app, add).exit_code == 2
        assert registry.read_bytes() == original

    manifest.write_text("id: ext-agent\nclass: replacement:Agent\n")
    source = project / "replacement.py"
    fake = '"""\nclass Agent:\n    ...\n"""\nclass Outer:\n    class Agent: ...\n'
    alias = "from absent_framework import Base\nAgent = Base\n"
    for code, metadata, message in (
        (fake, "", "Cannot find"),
        ("return 1\nclass Agent: ...", "", "Cannot parse"),
        ("class Agent: ...\nAgent = None", "", "Cannot find"),
        ("class Agent: ...\nimport os as Agent", "", "Cannot find"),
        (
            "f(\nAgent = 1\n)\ntry: ...\nexcept TypeError, ValueError: ...",
            '[project]\nrequires-python = ">=3.14"',
            "Cannot find",
        ),
        ("class Agent: @", "", "Cannot parse"),
        (alias, "[project", "pyproject.toml"),
        (alias, '[project]\nrequires-python = "whoops"', "requires-python"),
        (alias, '[project]\ndependencies = "abc"', "dependencies"),
    ):
        source.write_text(code)
        (project / "pyproject.toml").write_text(metadata)
        result = runner.invoke(app, add)
        assert result.exit_code == 2 and "Added agent" not in result.output
        # Rich can wrap even the filename when the project path is long.
        error = "".join(line.strip("│ ") for line in result.output.splitlines())
        assert message in error
        assert registry.read_bytes() == original

    (project / "pyproject.toml").write_text('[project]\nrequires-python = ">=3.14"')
    # Python 3.14 allows multiple exception types without parentheses.
    source.write_text(
        "from absent_framework import Base as Agent\ntry: ...\nexcept TypeError, ValueError: ...\n"
    )
    assert runner.invoke(app, add).exit_code == 0
    assert get_agent_spec("ext-agent").requires_python == ">=3.14"
    source.write_text("class Other: ...\n")
    with pytest.raises(ValueError, match="Cannot find"):
        get_agent_spec("ext-agent")
    assert "unavailable" in runner.invoke(app, ["agent", "list"]).output


@pytest.mark.parametrize(
    ("field", "value"),
    [("id", "byo.langgraph"), ("id", "Bad Id"), ("class", "no_colon")],
)
def test_manifest_rejects_invalid_fields(field: str, value: str) -> None:
    data = {"id": "ok", "class": "pkg.mod:Agent", field: value}
    with pytest.raises(ValueError):
        AgentManifest.model_validate(data)


def test_flat_harness_uses_only_its_project_and_probes_its_model(agent_project):
    from nika.agents.config import resolve_agent_model
    from nika.run_config.loader import load_run_config
    from nika.tui.data import load_profile

    root = agent_project.parent
    (root / "pyproject.toml").write_text('[project]\ndependencies=["unrelated"]')
    (agent_project / "adapter.py").write_text("class Agent: pass")
    (agent_project / "nika-agent.yaml").write_text(
        "id: plain\nclass: adapter:Agent\ndefault_model: demo\n"
    )
    cli = CliRunner()
    assert cli.invoke(app, ["agent", "add", str(agent_project)]).exit_code == 0
    spec = get_agent_spec("plain")
    assert not spec.packages and not spec.subscription

    config = root / "config.yaml"
    config.write_text(
        "agent:\n  type: plain\n  provider: custom\n  base_url: http://test.invalid/v1\n"
    )
    with patch("nika.agents.endpoint_probe.httpx.get") as request:
        request.return_value.status_code = 200
        request.return_value.json.return_value = {"data": [{"id": "other"}]}
        check = cli.invoke(
            app, ["agent", "check", "--run-config", str(config), "--json"]
        )
    assert check.exit_code == 0, check.output
    result = json.loads(check.stdout)
    cfg = load_run_config(config)
    assert (
        result["model"]
        == load_profile(config).model
        == resolve_agent_model("plain", config=cfg)
        == "demo"
    )
    assert result["status"] == "model_not_listed"
    assert resolve_agent_model("plain", "override", config=cfg) == "override"


@pytest.mark.parametrize("family", ["openai", "anthropic"])
def test_official_provider_selects_its_key_even_for_a_different_family(
    agent_project, monkeypatch, family
):
    from nika.agents.sandbox.model_proxy import resolve_model_upstream

    manifest = agent_project / "nika-agent.yaml"
    manifest.write_text(
        f"id: ext-agent\nclass: ext_agent_pkg.agent:ExternalAgent\ncredential_family: {family}\nsubscription: true\n"
    )
    assert CliRunner().invoke(app, ["agent", "add", str(agent_project)]).exit_code == 0
    assert get_agent_spec("ext-agent").subscription
    env_file = agent_project / ".env"
    env_file.write_text("")
    keys = {"openai": "no-key", "anthropic": "test-anthropic"}
    for provider, key in keys.items():
        monkeypatch.setenv(provider.upper() + "_API_KEY", key)
        monkeypatch.setenv(provider.upper() + "_BASE_URL", f"http://{provider}.invalid")
    with patch("nika.agents.sandbox.model_proxy._subscription_upstream") as login:
        for provider in ("openai", "anthropic"):
            upstream = resolve_model_upstream(
                agent_type="ext-agent", provider=provider, env_file=env_file
            )
            assert upstream.credential == keys[provider]
            assert upstream.url == f"http://{provider}.invalid"
            assert upstream.anthropic == (provider == "anthropic")
        login.assert_not_called()
