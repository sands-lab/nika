"""Docker E2E: quiet benchmark CLI output + inspect over real mock-agent artifacts.

Requires Docker. Run:

    uv run pytest tests/benchmark/test_run_output_e2e.py -m "e2e and not live" -v
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml
from starlette.testclient import TestClient

from nika.inspect.server import create_inspect_app
from nika.utils.session_id import resolve_session_tag
from tests.benchmark.helpers import inject_params_from_benchmark_yaml
from tests.benchmark.trial_helpers import cleanup_benchmark_sessions

_REPO_ROOT = Path(__file__).resolve().parents[2]

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.usefixtures("docker_daemon"),
]


@pytest.fixture
def result_dir(tmp_path: Path):
    root = tmp_path / "run-output"
    try:
        yield root
    finally:
        cleanup_benchmark_sessions(root)


def test_quiet_cli_and_inspect(tmp_path: Path, result_dir: Path) -> None:
    row = {
        "scenario": "dc_clos",
        "failure": "link_down",
        "topo_size": "s",
        "inject": inject_params_from_benchmark_yaml("dc_clos", "link_down", "s"),
    }
    config = tmp_path / "cases.yaml"
    config.write_text(
        yaml.safe_dump({"cases": [row]}, sort_keys=False), encoding="utf-8"
    )

    def run(*args: str) -> str:
        proc = subprocess.run(
            [
                "uv",
                "run",
                "nika",
                "benchmark",
                "run",
                "--config",
                str(config),
                *args,
                "--agent",
                "mock",
                "--model",
                "mock-v1",
                "-n",
                "5",
                "-y",
                "--result_dir",
                str(result_dir),
                "--session-tag",
                resolve_session_tag(context="test"),
            ],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
        )
        output = proc.stdout + proc.stderr
        assert proc.returncode == 0, output
        return output

    output = run("--batch-size", "1")
    assert "Plan:" in output
    assert "1/1 run(s) remaining" in output
    assert "1 case(s) × 1 trial(s)/case" in output
    assert "Pending (1):" in output
    assert "Done: (none)" in output
    assert "NIKA benchmark summary" in output or "rca_f1" in output
    assert "nika inspect --result-dir" in output
    assert "→ start" in output or "✓ done" in output
    assert "dc_clos" in output and "link_down" in output

    # Quiet default: no per-trial operational spam / full paths.
    assert "Running benchmark for Failure:" not in output
    assert "benchmark_done " not in output
    assert " skip (already complete" not in output
    assert "Resuming run:" not in output
    # Third-party MCP/httpx INFO must stay off the default console.
    assert "StreamableHTTP" not in output
    assert "HTTP Request:" not in output
    assert "Negotiated protocol version" not in output
    assert "Processing request of type" not in output

    # Non-TTY progress fallback or live header.
    assert "Progress:" in output or "✓ done" in output or "avg rca_f1" in output

    trials_root = result_dir / "trials"
    assert trials_root.is_dir()
    trial_dirs = [p for p in trials_root.iterdir() if p.is_dir()]
    assert len(trial_dirs) == 1
    trial_dir = trial_dirs[0]
    for name in (
        "run.json",
        "submission.json",
        "eval_metrics.json",
        "ground_truth.json",
    ):
        assert (trial_dir / name).is_file(), name

    run_meta = json.loads((trial_dir / "run.json").read_text(encoding="utf-8"))
    assert run_meta.get("agent_type") == "mock"
    assert run_meta.get("status") == "finished"
    session_id = str(run_meta["session_id"])

    with TestClient(create_inspect_app(results_root=result_dir)) as client:
        listed = client.get("/api/sessions")
        assert listed.status_code == 200, listed.text
        sessions = listed.json()["sessions"]
        assert any(s.get("session_id") == session_id for s in sessions), sessions

        for suffix in ("", "/scores", "/timeline"):
            response = client.get(f"/api/sessions/{session_id}{suffix}")
            assert response.status_code == 200, (suffix, response.text)

    # Verbose resume when already complete: plan shows zero pending.
    verbose = run("-v")
    assert "All 1 trial(s) already complete" in verbose or "0/" in verbose
