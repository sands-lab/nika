from __future__ import annotations

import importlib
import shutil
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from nika.cli.main import app

pytestmark = pytest.mark.unit

_RUNNER = CliRunner()
CLI_COMMAND_MODULES = [
    "nika.cli.commands.case",
    "nika.cli.commands.agent",
    "nika.cli.commands.benchmark",
    "nika.cli.commands.config_cmd",
    "nika.cli.commands.env",
    "nika.cli.commands.evaluation",
    "nika.cli.commands.exec",
    "nika.cli.commands.failure",
    "nika.cli.commands.inspect_cmd",
    "nika.cli.commands.remote",
    "nika.cli.commands.session",
    "nika.cli.commands.traffic",
    "nika.cli.commands.tui",
]
CLI_HANDLER_WORKFLOWS = [
    "nika.workflows.agent.run",
    "nika.workflows.benchmark.run",
    "nika.workflows.benchmark.task_label",
    "nika.execution.env_start",
    "nika.workflows.eval.clean",
    "nika.workflows.eval.session",
    "nika.workflows.eval.summary",
    "nika.execution.fault_inject",
    "nika.execution.session_close",
    "nika.execution.containers",
    "nika.execution.sessions",
]
CLI_HELP_ARGS = [
    ["--help"],
    ["case", "--help"],
    ["case", "browse", "--help"],
    ["case", "run", "--help"],
    ["agent", "--help"],
    ["agent", "list", "--help"],
    ["agent", "check", "--help"],
    ["agent", "run", "--help"],
    ["benchmark", "--help"],
    ["benchmark", "run", "--help"],
    ["benchmark", "list", "--help"],
    ["benchmark", "describe", "--help"],
    ["config", "--help"],
    ["config", "show", "--help"],
    ["config", "set", "--help"],
    ["env", "--help"],
    ["env", "list", "--help"],
    ["env", "run", "--help"],
    ["env", "ps", "--help"],
    ["eval", "--help"],
    ["eval", "metrics", "--help"],
    ["eval", "judge", "--help"],
    ["eval", "summary", "--help"],
    ["eval", "clean", "--help"],
    ["exec", "--help"],
    ["failure", "--help"],
    ["failure", "list", "--help"],
    ["failure", "inject", "--help"],
    ["failure", "describe", "--help"],
    ["failure", "ps", "--help"],
    ["inspect", "--help"],
    ["session", "--help"],
    ["session", "ps", "--help"],
    ["session", "inspect", "--help"],
    ["session", "containers", "--help"],
    ["session", "close", "--help"],
    ["session", "wipe", "--help"],
    ["remote", "--help"],
    ["remote", "serve", "--help"],
    ["remote", "health", "--help"],
    ["traffic", "--help"],
    ["traffic", "list", "--help"],
    ["traffic", "run", "--help"],
    ["tui", "--help"],
]
CLI_READ_ONLY_ARGS = [
    ["agent", "list"],
    ["traffic", "list"],
    ["session", "ps"],
]


class CliSmokeTest:
    def test_cli_imports(self) -> None:
        for module_name in [*CLI_COMMAND_MODULES, *CLI_HANDLER_WORKFLOWS]:
            importlib.import_module(module_name)
        assert callable(
            importlib.import_module("nika.workflows.eval.clean").run_eval_clean
        )

    def test_cli_help_invocations(self) -> None:
        expected_flags = {
            ("agent", "run"): ("--problem", "--reasoning-effort"),
            ("benchmark", "run"): ("--split", "--task-id", "--reasoning-effort"),
        }
        for args in CLI_HELP_ARGS:
            result = _RUNNER.invoke(app, args, env={"COLUMNS": "120", "NO_COLOR": "1"})
            assert result.exit_code == 0, (args, result.output)
            for flag in expected_flags.get(tuple(args[:-1]), ()):
                assert flag in result.output, (args, flag)

    def test_cli_read_only_invocations(self) -> None:
        env_list = _RUNNER.invoke(app, ["env", "list"])
        assert env_list.exit_code == 0, env_list.output
        listed = {
            line.split()[0]
            for line in env_list.output.splitlines()
            if line.strip()
            and not line.startswith("SCENARIO")
            and not set(line.strip()) <= {"-"}
        }
        assert "dc_clos" in listed
        assert "campus_lan" in listed

        failure_list = _RUNNER.invoke(app, ["failure", "list"])
        assert failure_list.exit_code == 0, failure_list.output
        assert "link_down" in failure_list.output

        for args in CLI_READ_ONLY_ARGS:
            result = _RUNNER.invoke(app, args)
            assert result.exit_code == 0, result.output

    def test_env_run_forwards_published_scenario(self) -> None:
        with patch(
            "nika.execution.env_start.start_net_env", return_value="session-test"
        ) as mocked:
            default = _RUNNER.invoke(app, ["env", "run", "dc_clos", "-s", "s"])
            assert default.exit_code == 0, default.output
            assert mocked.call_args.args[0] == "dc_clos"
            assert mocked.call_args.args[1] == "s"
            assert mocked.call_args.kwargs["static_validation"] is None

            enabled = _RUNNER.invoke(
                app, ["env", "run", "campus_lan", "-s", "s", "--static-validation"]
            )
            assert enabled.exit_code == 0, enabled.output
            assert mocked.call_args.args[0] == "campus_lan"
            assert mocked.call_args.kwargs["static_validation"] is True

    def test_failure_inject_forwards_failure_and_sets(self) -> None:
        with patch("nika.execution.fault_inject.inject_failure") as mocked:
            result = _RUNNER.invoke(
                app,
                [
                    "failure",
                    "inject",
                    "link_down",
                    "--session_id",
                    "sess-dc",
                    "--set",
                    "host_name=client_0",
                    "--set",
                    "intf_name=eth0",
                ],
            )
        assert result.exit_code == 0, result.output
        assert mocked.call_args.args[0] == ["link_down"]
        assert mocked.call_args.kwargs["session_id"] == "sess-dc"
        assert mocked.call_args.kwargs["param_overrides"] == {
            "host_name": "client_0",
            "intf_name": "eth0",
        }

    @pytest.mark.parametrize("status", [0, 127])
    def test_web_traffic_runs_one_page_per_client_in_the_session_lab(
        self, status: int
    ) -> None:
        session = {
            "status": "running",
            "lab_name": "campus_lan__test",
            "scenario_name": "campus_lan",
            "scenario_topo_size": "s",
        }
        with (
            patch(
                "nika.utils.session_store.SessionStore.get_session",
                return_value=session,
            ),
            patch("nika.traffic.web_access.KatharaAPIALL", autospec=True) as api,
        ):
            execute = api.return_value.exec_cmd
            execute.return_value = f"__rc={status}\n"
            result = _RUNNER.invoke(
                app,
                "traffic run web --session_id web --no-loop --pages-min 1 --pages-max 1 "
                "--request-delay-min 0 --request-delay-max 0",
            )
        api.assert_called_once_with(lab_name=session["lab_name"])
        calls = execute.call_args_list
        clients = [call.args[0] for call in calls]
        assert len(clients) == len(set(clients))
        if status:
            assert result.exit_code != 0 and "rc=127" in str(result.exception)
        else:
            assert result.exit_code == 0, result.exception
            assert sorted(clients) == ["pc_1_1_1_1", "pc_2_1_1_1"]
        assert all("ab -n 500 -c 200 -k http://web" in call.args[1] for call in calls)

    def test_session_close_forwards_session_id(self) -> None:
        with patch("nika.execution.session_close.close_session") as mocked:
            result = _RUNNER.invoke(
                app, ["session", "close", "--session_id", "sess-1", "-y"]
            )
        assert result.exit_code == 0, result.output
        assert mocked.call_args.kwargs["session_id"] == "sess-1"

    def test_benchmark_run_defaults_to_candidate_catalog(self) -> None:
        with patch(
            "nika.workflows.benchmark.run.run_benchmark_trials"
        ) as run_from_yaml:
            result = _RUNNER.invoke(app, ["benchmark", "run", "-m", "mock-v1"])
        assert result.exit_code == 0, result.output
        assert run_from_yaml.call_args.kwargs["benchmark_file"].endswith(
            "benchmark/working/pool"
        )

        both = _RUNNER.invoke(
            app,
            [
                "benchmark",
                "run",
                "--config",
                "benchmark/working/pool",
                "--release",
                "0.1.0",
                "-m",
                "mock-v1",
            ],
        )
        assert both.exit_code != 0
        both_text = f"{both.output}\n{both.stderr or ''}"
        assert "--config" in both_text and "--release" in both_text

    @pytest.mark.parametrize("version", ["0.1.0", "0.2.0", "local", "nika@local"])
    def test_benchmark_run_bundled_file_uses_release(
        self, version, tmp_path, monkeypatch
    ) -> None:
        from nika.release.catalog import load_release

        if version in {"local", "nika@local"}:
            from nika.release.freeze import freeze_release
            from tests.benchmark.trial_helpers import ROW_A, mini_cases_yaml

            monkeypatch.setattr(
                "nika.release.catalog.RELEASES_DIR", tmp_path / "releases"
            )
            freeze_release(
                version="local",
                source_cases=mini_cases_yaml(tmp_path / "cases.yaml", [ROW_A]),
            )
        path = load_release(version, split="dev", read_tasks=False).cases_path
        if version == "nika@local":
            alias = shutil.copytree(path.parent, path.parent.with_name(version))
            path = alias / path.name
        with (
            patch("nika.workflows.benchmark.run.run_benchmark_from_release") as run,
            patch("nika.workflows.benchmark.run.run_benchmark_trials") as ad_hoc,
        ):
            result = _RUNNER.invoke(
                app, ["benchmark", "run", "--config", str(path), "-m", "mock-v1"]
            )
        ad_hoc.assert_not_called()
        if version == "nika@local":
            assert result.exit_code == 1, result.output
            assert "declares version" in result.output
            run.assert_not_called()
            return
        assert result.exit_code == 0, result.output
        assert run.call_args.kwargs["release_ref"] == version
        assert run.call_args.kwargs["split"] == "dev"

    def test_benchmark_run_forwards_split(self) -> None:
        with patch(
            "nika.workflows.benchmark.run.run_benchmark_from_release"
        ) as run_from_release:
            result = _RUNNER.invoke(
                app,
                [
                    "benchmark",
                    "run",
                    "--release",
                    "0.2.0",
                    "--split",
                    "dev",
                    "--result_dir",
                    "/tmp/nika-split-smoke",
                    "-m",
                    "mock-v1",
                    "-n",
                    "17",
                ],
            )
        assert result.exit_code == 0, result.output
        options = run_from_release.call_args.kwargs
        assert options["split"] == "dev"
        assert options["continue_on_error"] is True
        assert options["model"] == "mock-v1"
        assert options["max_steps"] == 17

    def test_benchmark_run_single_case_allows_healthy_without_set(self) -> None:
        with patch(
            "nika.workflows.benchmark.trial_execution.run_single_case"
        ) as run_single:
            result = _RUNNER.invoke(
                app,
                [
                    "benchmark",
                    "run",
                    "dc_clos",
                    "-s",
                    "s",
                    "--problem",
                    "healthy",
                    "-m",
                    "mock-v1",
                ],
            )
        assert result.exit_code == 0, result.output
        assert run_single.call_args.kwargs["row"] == {
            "failure": "healthy",
            "scenario": "dc_clos",
            "topo_size": "s",
            "inject": {},
        }

    def test_benchmark_run_handles_engine_error_without_traceback(self) -> None:
        from nika.benchmark_engine.container import EngineContainerError

        with patch(
            "nika.workflows.benchmark.run.run_benchmark_from_release",
            side_effect=EngineContainerError("engine ref missing"),
        ):
            result = _RUNNER.invoke(
                app,
                ["benchmark", "run", "--release", "0.3.0", "-m", "mock-v1"],
            )
        assert result.exit_code == 1
        assert "engine ref missing" in f"{result.output}\n{result.stderr or ''}"


def test_remote_serve_binds_loopback_by_default() -> None:
    with patch("nika.remote.server.serve_remote") as serve:
        result = _RUNNER.invoke(app, ["remote", "serve"])
    assert result.exit_code == 0, result.output
    serve.assert_called_once_with(host="127.0.0.1", port=8700)
