"""Public task ids, catalog lookup, and --task-id filtering."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from nika.cli.main import app
from nika.release.catalog import DEFAULT_RELEASE_VERSION, load_release
from nika.run_config.loader import ENV_RUN_CONFIG
from nika.task_identity import (
    describe_task_payload,
    index_rows_by_task_id,
    parse_task_selector,
    task_id_for_row,
)
from nika.workflows.benchmark.run import run_benchmark_from_release
from nika.workflows.benchmark.trials import expand_trials, select_trials, trial_dirname
from tests.benchmark.trial_helpers import (
    ROW_A,
    ROW_B,
    mini_cases_yaml,
    published_engine,
)

pytestmark = pytest.mark.unit

_RUNNER = CliRunner()
TASK_A = "dc_clos__link_down__s__h3566275c1949"
TASK_B = "dc_clos__link_flap__s__h5bcbcbe7247d"


@pytest.fixture(autouse=True)
def _isolate_run_config(monkeypatch: pytest.MonkeyPatch):
    """CLI invokes persist effective config; do not leak release into later tests."""
    monkeypatch.delenv(ENV_RUN_CONFIG, raising=False)
    # The runs are mocked; provider credentials are not under test.
    monkeypatch.setattr(
        "nika.agents.sandbox.model_proxy.require_agent_credentials",
        lambda *args, **kwargs: None,
    )


class TestTaskSelectors:
    def test_parse_case_and_trial_ids(self) -> None:
        assert parse_task_selector(TASK_A) == (TASK_A, None)
        assert parse_task_selector(f"{TASK_A}__t02") == (TASK_A, 2)
        assert parse_task_selector(f"  {TASK_A}__t12  ") == (TASK_A, 12)

        with pytest.raises(ValueError, match="non-empty"):
            parse_task_selector("  ")

    def test_duplicate_task_ids_raise(self) -> None:
        with pytest.raises(ValueError, match="Duplicate task_id"):
            index_rows_by_task_id([ROW_A, dict(ROW_A)])
        with pytest.raises(ValueError, match="Duplicate task_id"):
            expand_trials([ROW_A, dict(ROW_A)], n_trials=2)

    def test_catalog_exposes_task_identity_and_injection_without_truth(self):
        assert task_id_for_row(ROW_A) == TASK_A
        assert task_id_for_row(ROW_B) == TASK_B
        payload = describe_task_payload(ROW_A)
        assert payload["task_id"] == TASK_A
        assert payload["inject"] == {"host_name": "client_1_1", "intf_name": "eth0"}
        assert "root_causes" not in payload


def test_task_and_trial_selectors_preserve_trial_major_order():
    trials = expand_trials([ROW_A, ROW_B], n_trials=3)
    assert [t.trial_id for t in select_trials(trials, [TASK_B])] == [
        trial_dirname(TASK_B, i) for i in (1, 2, 3)
    ]
    assert [t.trial_id for t in select_trials(trials, [f"{TASK_A}__t02"])] == [
        trial_dirname(TASK_A, 2)
    ]
    # CLI selector order must not reintroduce case-major scheduling.
    both = expand_trials([ROW_A, ROW_B], n_trials=2)
    assert [
        (t.case_key, t.trial_index) for t in select_trials(both, [TASK_B, TASK_A])
    ] == [(TASK_A, 1), (TASK_B, 1), (TASK_A, 2), (TASK_B, 2)]
    unfiltered = expand_trials([ROW_A], n_trials=2)
    assert select_trials(unfiltered, []) == unfiltered
    with pytest.raises(ValueError, match="Unknown task id"):
        select_trials(expand_trials([ROW_A], n_trials=1), ["no-such-task"])


class TestReleaseTaskIdGate:
    def test_unknown_task_id_fails_before_any_trial(
        self, tmp_path: Path, published_release
    ) -> None:
        release = published_release("0.2.0", "test")
        result_dir = tmp_path / "run"
        with (
            published_engine(release),
            patch(
                "nika.workflows.benchmark.release_plan.ensure_release_images"
            ) as images,
            patch("nika.workflows.benchmark.run.run_benchmark_trials") as runner,
        ):
            with pytest.raises(ValueError, match="Unknown task id"):
                run_benchmark_from_release(
                    "0.2.0",
                    agent_type="mock",
                    llm_provider=None,
                    model="mock-v1",
                    max_steps=None,
                    split="test",
                    result_dir=str(result_dir),
                    check_images=True,
                    release=release,
                    task_ids=["missing-task"],
                )
        images.assert_not_called()
        runner.assert_not_called()
        assert not (result_dir / "run.json").exists()

    def test_scoped_run_keeps_full_job_scope(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], published_release
    ) -> None:
        release = published_release("0.2.0", "test")
        task_id = task_id_for_row(release.cases[0])
        result_dir = tmp_path / "run"
        with (
            published_engine(release),
            patch(
                "nika.workflows.benchmark.batch_scheduler.run_trials_batch",
                return_value=[],
            ) as runner,
            patch(
                "nika.metrics.run_progress.benchmark_runs_dir",
                lambda: tmp_path / "benchmark_runs",
            ),
        ):
            run_benchmark_from_release(
                "0.2.0",
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=None,
                split="test",
                result_dir=str(result_dir),
                check_images=False,
                release=release,
                task_ids=[f"{task_id}__t02"],
            )
        runner.assert_called_once()
        job = json.loads((result_dir / "run.json").read_text(encoding="utf-8"))
        assert "task_ids" not in job
        assert "planned_trial_count" not in job
        assert job["case_count"] == release.case_count
        assert job["provenance"]["engine"]["tag"] == release.manifest["engine"]["tag"]
        progress = json.loads(
            (tmp_path / "benchmark_runs" / f"{job['run_id']}.json").read_text(
                encoding="utf-8"
            )
        )
        assert progress["total_trials"] == release.case_count * release.n_trials
        plan = " ".join(capsys.readouterr().out.split())
        assert "1/1 run(s) remaining" in plan
        assert "1 case(s), 1 of 3 trial(s) selected" in plan


@pytest.mark.parametrize("version,count", [("0.1.0", 150), ("0.2.0", 85)])
@pytest.mark.parametrize("by_path", [False, True])
def test_pinned_catalog_uses_the_engines_ids(
    version, count, by_path, published_release
):
    from nika.benchmark_engine.container import EngineContainerError

    release = published_release(version, "test")
    source = (
        ["--config", str(release.cases_path)]
        if by_path
        else ["--release", version, "--split", "test"]
    )
    with published_engine(release) as engine:
        listed = _RUNNER.invoke(app, ["benchmark", "list", *source, "--json"])
        assert listed.exit_code == 0, listed.output
        ids = [entry["task_id"] for entry in json.loads(listed.output)]
        assert len(ids) == len(set(ids)) == count
        assert ids == [task.task_id for task in engine.list_tasks.return_value.tasks]
        with patch(
            "nika.benchmark_engine.container.describe_release_task",
            side_effect=EngineContainerError("unsupported"),
        ):
            described = _RUNNER.invoke(
                app, ["benchmark", "describe", ids[0] + "__t02", *source, "--oracle"]
            )
        assert described.exit_code == 0, described.output
        assert f"task_id: {ids[0]}" in described.output
        assert f"oracle: unavailable offline for release {version}" in described.output


class TestBenchmarkCatalogCli:
    def test_list_and_describe_config(self, tmp_path: Path) -> None:
        path = mini_cases_yaml(tmp_path / "cases.yaml")
        listed = _RUNNER.invoke(app, ["benchmark", "list", "--config", str(path)])
        assert listed.exit_code == 0, listed.output
        header = listed.output.splitlines()[0]
        assert header.startswith("SCENARIO")
        assert header.rstrip().endswith("TASK_ID")
        assert TASK_A in listed.output
        assert TASK_B in listed.output
        assert "link_down" in listed.output

        for selector in (TASK_A, f"{TASK_A}__t01"):
            described = _RUNNER.invoke(
                app, ["benchmark", "describe", selector, "--config", str(path)]
            )
            assert described.exit_code == 0, described.output
            assert f"task_id: {TASK_A}" in described.output
            assert "host_name: client_1_1" in described.output
            assert "intf_name: eth0" in described.output

        result = _RUNNER.invoke(
            app, ["benchmark", "list", "--config", str(path), "--json"]
        )
        assert result.exit_code == 0, result.output
        assert [row["task_id"] for row in json.loads(result.output)] == [TASK_A, TASK_B]

    def test_external_manifest_cannot_select_an_engine(self, tmp_path: Path) -> None:
        release = load_release("0.1.0", split="dev", read_tasks=False)
        root = tmp_path / release.version
        root.mkdir()
        for source in (release.root / "RELEASE.yaml", release.cases_path):
            (root / source.name).write_bytes(source.read_bytes())
        path = root / release.cases_path.name
        with patch(
            "nika.workflows.benchmark.run_settings.pinned_release_tasks"
        ) as tasks:
            result = _RUNNER.invoke(
                app, ["benchmark", "list", "--config", str(path), "--json"]
            )
        tasks.assert_not_called()
        assert result.exit_code == 0, result.output
        assert len(json.loads(result.output)) == release.case_count

    def test_list_without_source_summarizes_releases(self) -> None:
        result = _RUNNER.invoke(app, ["benchmark", "list", "--json"])
        assert result.exit_code == 0, result.output
        payload = {item["version"]: item for item in json.loads(result.output)}
        release = load_release(DEFAULT_RELEASE_VERSION)
        summary = payload[DEFAULT_RELEASE_VERSION]
        assert "default" in summary["status"]
        assert summary["splits"][release.split] == release.case_count

    def test_describe_unknown_id(self, tmp_path: Path) -> None:
        path = mini_cases_yaml(tmp_path / "cases.yaml")
        result = _RUNNER.invoke(
            app, ["benchmark", "describe", "missing-task", "--config", str(path)]
        )
        assert result.exit_code != 0
        text = f"{result.output}\n{result.stderr or ''}"
        assert "Unknown task id" in text

    @pytest.mark.parametrize(
        ("runner", "second"),
        [
            ("run_benchmark_trials", f"{TASK_B}__t01"),
            ("run_benchmark_from_release", f"{TASK_A}__t02"),
        ],
    )
    def test_run_forwards_task_ids(self, tmp_path, runner, second):
        source = (
            ["--config", str(mini_cases_yaml(tmp_path / "cases.yaml"))]
            if runner == "run_benchmark_trials"
            else ["--release", "0.2.0", "--split", "test"]
        )
        selectors = ["--task-id", TASK_A, "--task-id", second]
        with patch(f"nika.workflows.benchmark.run.{runner}") as run:
            result = _RUNNER.invoke(
                app, ["benchmark", "run", *source, *selectors, "-m", "mock-v1"]
            )
        assert result.exit_code == 0, result.output
        assert run.call_args.kwargs["task_ids"] == [TASK_A, second]

    @pytest.mark.parametrize("source", ["release", "config", "run-config"])
    def test_release_rejects_device_filters(
        self, source: str, tmp_path: Path, published_dev_manifest
    ) -> None:
        release = published_dev_manifest
        settings = tmp_path / "settings.yaml"
        settings.write_text("benchmark: {release: '0.2.0', split: dev}\n")
        selectors = {
            "release": ["--release", release.version, "--device-profile", "frr"],
            "config": ["--config", str(release.cases_path), "--skip-licensed"],
            "run-config": ["--run-config", str(settings), "--skip-licensed"],
        }
        with patch("nika.workflows.benchmark.run.run_benchmark_from_release") as run:
            result = _RUNNER.invoke(
                app, ["benchmark", "run", *selectors[source], "-m", "mock-v1"]
            )
        assert result.exit_code == 2, result.output
        assert "--device-profile" in result.output
        run.assert_not_called()

    def test_run_rejects_task_id_in_single_case_mode(self) -> None:
        result = _RUNNER.invoke(
            app,
            [
                "benchmark",
                "run",
                "dc_clos",
                "--problem",
                "link_down",
                "-s",
                "s",
                "--set",
                "host_name=client_1_1",
                "--set",
                "intf_name=eth0",
                "--task-id",
                TASK_A,
                "-m",
                "mock-v1",
            ],
        )
        assert result.exit_code != 0
        text = f"{result.output}\n{result.stderr or ''}"
        assert "--task-id" in text
