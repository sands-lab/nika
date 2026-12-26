"""CLI tests for task-mode ``nika agent run --problem``."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from nika.cli.main import app

pytestmark = pytest.mark.unit

_RUNNER = CliRunner()


@pytest.mark.parametrize(
    ("args", "conflict"),
    [
        (
            ["--problem", "dc_clos_s_link_down", "--session_id", "fake-session"],
            "--session_id",
        ),
        (["--set", "host_name=pc1"], "--set"),
        (["--result_dir", "results"], "--result_dir"),
    ],
)
def test_agent_run_rejects_mixed_modes(args, conflict):
    result = _RUNNER.invoke(
        app,
        ["agent", "run", "-a", "cli.claude", "-m", "mock-v1", *args],
        env={"COLUMNS": "120", "NO_COLOR": "1"},
    )
    assert result.exit_code == 2
    assert conflict in result.output and "--problem" in result.output


@pytest.mark.parametrize("override", [None, "pc_0_1"])
def test_task_mode_forwards_resolved_case(tmp_path: Path, override: str | None) -> None:
    args = ["agent", "run", "--problem", "dc_clos_s_link_down"]
    if override:
        args.extend(["-a", "cli.claude", "--set", f"host_name={override}"])
    else:
        config = tmp_path / "nika.yaml"
        config.write_text("agent:\n  type: cli.claude\n  provider: anthropic\n")
        args.extend(["--run-config", str(config), "--result_dir", str(tmp_path)])
    inject = {"host_name": override or "pc2", "intf_name": "eth0"}
    with (
        patch(
            "nika.workflows.benchmark.task_label.resolve_default_inject_params",
            return_value=inject,
        ) as resolve,
        patch("nika.task.validate_inject_params") as validate,
        patch("nika.workflows.benchmark.trial_execution.run_single_case") as run,
    ):
        result = _RUNNER.invoke(app, args, env={"NIKA_RUN_CONFIG": None})

    assert result.exit_code == 0, result.output
    resolve.assert_called_once_with(
        "dc_clos",
        "link_down",
        "s",
        overrides={"host_name": override} if override else None,
    )
    validate.assert_called_once_with("link_down", "dc_clos", inject)
    run.assert_called_once_with(
        row={
            "scenario": "dc_clos",
            "failure": "link_down",
            "topo_size": "s",
            "inject": inject,
        },
        agent_type="cli.claude",
        llm_provider=None,
        model=None,
        max_steps=None,
        result_dir=None if override else str(tmp_path),
    )


def test_session_mode_forwards_agent_options() -> None:
    with patch(
        "nika.workflows.agent.run.start_agent", autospec=True, return_value=None
    ) as start:
        result = _RUNNER.invoke(
            app,
            "agent run -a cli.claude -m mock-v1 -n 17 -e high --session_id sess-1".split(),
        )

    assert result.exit_code == 0, result.output
    assert start.call_args.args == ("cli.claude", None, "mock-v1", 17)
    assert start.call_args.kwargs["session_id"] == "sess-1"
    assert start.call_args.kwargs["reasoning_effort"] == "high"
