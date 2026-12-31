from __future__ import annotations

import json
import re
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from agent.protocols import DIAGNOSIS
from nika.benchmark_engine.container import image_id, resolve_engine_image
from nika.execution.session_close import close_session
from nika.release.catalog import load_release
from nika.run_config.loader import ENV_RUN_CONFIG
from nika.utils.session_id import resolve_session_tag
from nika.utils.session_store import SessionStore
from nika.workflows.benchmark.outcomes import (
    COUNTED_OUTCOMES,
    classify_trial_failure,
)
from nika.workflows.benchmark.resume import trial_runtime, trial_slot_record
from nika.workflows.benchmark.run import run_benchmark_from_release
from tests.agent.sandbox_support import (
    assert_sandbox_artifacts,
    sandbox_backend_available,
    sandbox_provider_credential_available,
)
from tests.benchmark.trial_helpers import cleanup_benchmark_sessions
from tests.support.integration_base import TEST_SESSION_ID_RE
from tests.support.integration_pipeline import (
    DEFAULT_INJECT_PARAMS,
    claude_cli_available,
    codex_cli_available,
    live_anthropic_test_config,
    live_codex_test_model,
    live_custom_base_url,
    live_openai_test_config,
    load_test_env,
)

pytestmark = [pytest.mark.e2e, pytest.mark.sandbox, pytest.mark.live]

load_test_env()

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BENCHMARK_DONE_RE = re.compile(
    r"benchmark_done session_id=(\S+) scenario=(\S+) failure=(\S+) session_dir=(\S+)"
)

_PARALLEL_CASES = (
    ("simple_bgp", "link_down"),
    ("simple_bgp", "link_flap"),
)

CLAUDE_PROVIDER, CLAUDE_MODEL = live_anthropic_test_config()
CODEX_MODEL = live_codex_test_model()
OPENAI_PROVIDER, OPENAI_MODEL = live_openai_test_config()


def _diagnosis_mcp_calls(session_path: Path) -> int:
    """Count the NIKA MCP tool calls of the diagnosis phase (not CLI built-ins)."""
    calls = 0
    lines = (session_path / "messages.jsonl").read_text(encoding="utf-8").splitlines()
    for entry in (json.loads(line) for line in lines if line.strip()):
        if entry.get("phase") != DIAGNOSIS:
            continue
        # Claude Code keeps its native stream; NIKA tools are mcp__<server>__*.
        claude = entry.get("claude_event") or {}
        if claude.get("type") == "assistant":
            calls += sum(
                1
                for block in (claude.get("message") or {}).get("content") or []
                if isinstance(block, dict)
                and block.get("type") == "tool_use"
                and str(block.get("name", "")).startswith("mcp__")
            )
        # Codex calls are logged as tool_start events; "bash" is its own shell.
        if entry.get("event") == "tool_start":
            name = str((entry.get("tool") or {}).get("name", ""))
            calls += bool(name) and name != "bash"
    return calls


def _assert_agent_activity(session_path: Path, *, agent_type: str) -> None:
    assert_sandbox_artifacts(session_path, agent_type)
    # The agent reached NIKA's MCP tools from inside the sandbox.
    assert _diagnosis_mcp_calls(session_path), (
        f"no MCP tool calls in the diagnosis under {session_path}: "
        f"{_agent_error(session_path) or 'no agent error'}"
    )


def _assert_scored_session(session_path: Path, *, agent_type: str) -> None:
    """Sandbox artifacts plus a scored outcome.

    Whether the agent solves the task within the step limit depends on the
    model, so a scored failure passes; infrastructure and endpoint failures
    do not.
    """
    run_meta = json.loads((session_path / "run.json").read_text(encoding="utf-8"))
    assert run_meta["outcome"] in COUNTED_OUTCOMES, (
        f"{session_path}: outcome {run_meta['outcome']}: {_agent_error(session_path)}"
    )
    _assert_agent_activity(session_path, agent_type=agent_type)
    if run_meta["outcome"] == "success":
        assert (session_path / "submission.json").is_file()

    metrics = json.loads((session_path / "eval_metrics.json").read_text())
    for field in (
        "detection_score",
        "localization_accuracy",
        "rca_accuracy",
        "tool_calls",
    ):
        assert field in metrics


def _agent_error(session_path: Path) -> str:
    """Return the message of the session's ``agent_error`` event, or ""."""
    log = session_path / "nika.jsonl"
    lines = log.read_text(encoding="utf-8").splitlines() if log.is_file() else []
    for entry in (json.loads(line) for line in lines if line.strip()):
        if entry.get("event") == "agent_error":
            return str(entry.get("message", ""))
    return ""


@pytest.fixture
def result_root(tmp_path: Path) -> Iterator[Path]:
    """Keep the host config copy outside the result tree and remove both on exit."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as scratch:
        root = Path(scratch) / "results"
        root.mkdir()
        try:
            yield root
        finally:
            # Single-case CLI runs write directly under root, outside trials/.
            for slot in root.iterdir():
                if not TEST_SESSION_ID_RE.fullmatch(slot.name):
                    continue
                store = SessionStore()
                runtime = trial_runtime(store, slot.name, slot, trial_slot_record(slot))
                if runtime is not None:
                    close_session(
                        session_id=slot.name,
                        expected_session_dir=slot,
                        expected_agent_session_id=runtime["agent_session_id"],
                        status="aborted",
                    )
                    assert not store.is_running(slot.name)
            cleanup_benchmark_sessions(root)


def _backend_run_config(
    root: Path, backend: str, *, base_url: str | None = None
) -> Path:
    """Copy the host run config with *backend* as the sandbox backend.

    *base_url* sets ``agent.base_url`` for runs that do not go through the CLI.
    """
    from nika.run_config.loader import resolve_run_config_path

    source = resolve_run_config_path()
    data = (
        yaml.safe_load(source.read_text(encoding="utf-8")) if source.is_file() else {}
    )
    data = data or {}
    data.setdefault("nika", {}).setdefault("sandbox", {})["backend"] = backend
    if base_url:
        data.setdefault("agent", {})["base_url"] = base_url
    config = root.parent / "config.yaml"
    config.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return config


class _SandboxBenchmark:
    sandbox_backend = "sbx"
    llm_provider = ""

    def setup_method(self) -> None:
        backend = self.sandbox_backend
        if not sandbox_backend_available(backend):
            pytest.skip(f"{backend} sandbox runtime not available")
        if not sandbox_provider_credential_available(
            self.llm_provider, backend=backend
        ):
            pytest.skip(f"{self.llm_provider} credentials for {backend} not available")


class _SandboxCliBenchmark(_SandboxBenchmark):
    agent_type: str
    model: str

    def _run_benchmark(self, root: Path, *args: str) -> tuple[int, str]:
        config = _backend_run_config(root, self.sandbox_backend)
        agent_args = ["-a", self.agent_type, "-p", self.llm_provider, "-m", self.model]
        if self.llm_provider == "custom":
            agent_args += ["--base-url", live_custom_base_url()]
        proc = subprocess.run(
            [
                "uv",
                "run",
                "python",
                "-m",
                "tests.support.nika_cli",
                "benchmark",
                "run",
                *args,
                "--result_dir",
                str(root),
                *agent_args,
                "-n",
                "10",
                "-y",
                "-v",
                "--run-config",
                str(config),
                "--session-tag",
                resolve_session_tag(context="test"),
            ],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
        )
        return proc.returncode, proc.stdout + proc.stderr

    def test_parallel_batch_produces_sandbox_artifacts(self, result_root: Path) -> None:
        """Each concurrent session must produce its own sandbox artifacts."""
        cases = [
            {
                "scenario": scenario,
                "failure": failure,
                "topo_size": "",
                "inject": DEFAULT_INJECT_PARAMS,
            }
            for scenario, failure in _PARALLEL_CASES
        ]
        config = result_root.parent / "cases.yaml"
        config.write_text(
            yaml.safe_dump({"cases": cases}, sort_keys=False), encoding="utf-8"
        )
        returncode, output = self._run_benchmark(
            result_root, "--config", str(config), "--batch-size", "2"
        )
        assert returncode == 0, output
        completed = _BENCHMARK_DONE_RE.findall(output)
        assert len(completed) == len(_PARALLEL_CASES), output
        assert len({sid for sid, *_ in completed}) == len(completed), completed
        sessions = {
            (scenario, failure): Path(path) for _, scenario, failure, path in completed
        }
        assert sessions.keys() == set(_PARALLEL_CASES), output
        assert len(set(sessions.values())) == len(completed), sessions
        for path in sessions.values():
            _assert_scored_session(path, agent_type=self.agent_type)


@pytest.mark.skipif(not claude_cli_available(), reason="Claude CLI not available")
class SandboxBenchmarkClaudeTest(_SandboxCliBenchmark):
    agent_type = "cli.claude"
    llm_provider = CLAUDE_PROVIDER
    model = CLAUDE_MODEL

    def test_single_case_produces_sandbox_artifacts(self, result_root: Path) -> None:
        returncode, output = self._run_benchmark(
            result_root,
            "simple_bgp",
            "--problem",
            "link_down",
            "--set",
            "host_name=pc1",
            "--set",
            "intf_name=eth0",
        )
        sessions = [path.parent for path in result_root.glob("*/run.json")]
        assert len(sessions) == 1, output
        session_dir = sessions[0]

        if returncode == 0:
            match = _BENCHMARK_DONE_RE.search(output)
            assert match is not None, (
                f"benchmark_done line missing in output:\n{output}"
            )
            _session_id, scenario, failure, done_dir = match.groups()
            assert (scenario, failure) == ("simple_bgp", "link_down")
            assert Path(done_dir) == session_dir
            _assert_scored_session(session_dir, agent_type=self.agent_type)
            return
        # A single case aborts on any agent failure, unlike a batch trial.
        # Accept only a failure the benchmark would score as the agent's.
        error = _agent_error(session_dir)
        assert error, f"no agent_error event under {session_dir}:\n{output}"
        outcome = classify_trial_failure(RuntimeError(error), session_dir=session_dir)
        assert outcome == "agent_failed", f"{outcome}: {error}\n{output}"
        _assert_agent_activity(session_dir, agent_type=self.agent_type)


@pytest.mark.skipif(not codex_cli_available(), reason="Codex CLI not available")
class SandboxBenchmarkCodexTest(_SandboxCliBenchmark):
    agent_type = "cli.codex"
    llm_provider = "openai"
    model = CODEX_MODEL


class SandboxBenchmarkOpenCodeTest(_SandboxCliBenchmark):
    agent_type = "cli.opencode"
    llm_provider = OPENAI_PROVIDER
    model = OPENAI_MODEL


class SandboxBenchmarkDshTest(_SandboxCliBenchmark):
    agent_type = "cli.dsh"
    llm_provider = OPENAI_PROVIDER
    model = OPENAI_MODEL


class SandboxEngineReleaseTest(_SandboxBenchmark):
    """A release that pins a benchmark engine, with the agent in a sandbox.

    The agent runs on this host and reaches the MCP gateway inside the engine
    container.
    """

    llm_provider = OPENAI_PROVIDER

    def test_pinned_release_produces_sandbox_artifacts(
        self, result_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = "dc_clos__receiver_resource_c__ha2be5b357067"
        base_url = live_custom_base_url() if OPENAI_PROVIDER == "custom" else None
        run_config = _backend_run_config(
            result_root, self.sandbox_backend, base_url=base_url
        )
        monkeypatch.setenv(ENV_RUN_CONFIG, str(run_config))
        pin = load_release("0.2.0", read_tasks=False).manifest["engine"]
        image = resolve_engine_image(pin)
        run_benchmark_from_release(
            release_ref="0.2.0",
            split="test",
            agent_type="byo.langgraph",
            llm_provider=OPENAI_PROVIDER,
            model=OPENAI_MODEL,
            max_steps=10,
            result_dir=str(result_root),
            session_tag=resolve_session_tag(context="test"),
            task_ids=[f"{task}__t01"],
            yes=True,
        )
        run_meta = json.loads((result_root / "run.json").read_text())
        assert run_meta["provenance"]["engine"]["image"] == image_id(image)
        _assert_scored_session(
            result_root / "trials" / f"{task}__t01", agent_type="byo.langgraph"
        )


class E2bBenchmarkClaudeTest(SandboxBenchmarkClaudeTest):
    sandbox_backend = "e2b"


class E2bBenchmarkCodexTest(SandboxBenchmarkCodexTest):
    sandbox_backend = "e2b"


class E2bBenchmarkOpenCodeTest(SandboxBenchmarkOpenCodeTest):
    sandbox_backend = "e2b"


class E2bBenchmarkDshTest(SandboxBenchmarkDshTest):
    sandbox_backend = "e2b"


class E2bEngineReleaseTest(SandboxEngineReleaseTest):
    sandbox_backend = "e2b"
