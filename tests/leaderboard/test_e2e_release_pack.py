"""End-to-end: mocked release run → template → pack → validate (no Docker)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from nika.cli.main import app
from nika.release.catalog import SCORING, load_run_record
from nika.workflows.benchmark.trials import expand_trials, is_valid_trial, trial_dir
from nika.workflows.leaderboard.meta_input import write_submission_templates
from nika.workflows.leaderboard.pack import pack_leaderboard_submission
from nika.workflows.leaderboard.schema import (
    IDENTITY_FILENAME,
    METADATA_FILENAME,
    METRICS_FILENAME,
    README_FILENAME,
    RESULTS_DIRNAME,
)
from nika.workflows.leaderboard.validate import validate_leaderboard_submission
from tests.leaderboard.helpers import (
    _fill_staging,
    _write_json,
    run_mini_release,
)

pytestmark = pytest.mark.contract


class TestReleaseRunToLeaderboardPackE2E:
    """No Docker: mock per-trial execution, then pack/validate a submission."""

    @pytest.mark.parametrize("primary", ["rca_f1", "utility"])
    def test_release_run_template_pack_validate(
        self, tmp_path: Path, primary: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scoring = dict(SCORING)
        if primary == "utility":
            from nika.benchmark_engine.engine import BenchmarkEngine
            from nika.benchmark_engine.protocol import Scores

            scoring.update(id="cost-aware", leaderboard_primary=primary)
            grade = BenchmarkEngine.score

            def cost_aware(self, handle, **kwargs):
                scores = grade(self, handle, **kwargs)
                return Scores(
                    status=scores.status,
                    scoring_id=scoring["id"],
                    metrics={**scores.metrics, primary: -25.0},
                )

            monkeypatch.setattr(BenchmarkEngine, "score", cost_aware)
        release, result_dir = run_mini_release(
            tmp_path,
            monkeypatch,
            outcomes=("success", "agent_failed"),
            scoring=scoring,
            success_metrics={primary: -25.0} if primary == "utility" else None,
        )

        job = load_run_record(result_dir)
        assert job is not None
        assert job["official"] is True
        assert job["agent_type"] == "mock"
        assert job["model"] == "mock-v1"
        assert job["n_trials"] == 2
        assert job["case_count"] == 1
        assert (result_dir / "RELEASE.lock.json").is_file()

        expected = expand_trials(release.cases, release.n_trials)
        assert len(expected) == 2
        for trial in expected:
            path = trial_dir(result_dir, trial.case_key, trial.trial_index)
            assert is_valid_trial(path), path

        staging = write_submission_templates(result_dir / "submission")
        _fill_staging(staging, name="E2E Mock Agent")

        package = pack_leaderboard_submission(
            result_dir,
            submission_dir=staging,
        ).scores_dir

        slug = "mock_mock_v1"
        assert package.name.endswith(f"_{slug}")
        assert package.parent == result_dir.resolve()
        assert (package / METADATA_FILENAME).is_file()
        assert (package / README_FILENAME).is_file()
        assert (package / RESULTS_DIRNAME / IDENTITY_FILENAME).is_file()
        assert (package / RESULTS_DIRNAME / METRICS_FILENAME).is_file()

        identity = yaml.safe_load(
            (package / RESULTS_DIRNAME / IDENTITY_FILENAME).read_text(encoding="utf-8")
        )
        assert "schema_version" not in identity
        assert identity["benchmark"]["version"] == release.version
        assert "digest" not in identity["benchmark"]
        assert "cases_sha256" not in identity["benchmark"]
        assert identity["benchmark"]["n_trials"] == 2
        assert identity["run"]["official"] is True
        assert identity["run"]["agent_type"] == "mock"
        assert identity["trajectories_relpath"] == (
            f"trajectories/{release.version}/{package.name}"
        )

        traj = package.parent / f"{package.name}_trajectories"
        assert traj.is_dir()
        assert (traj / "identity.yaml").is_file()
        assert (traj / "trials").is_dir()
        for trial_path in (package / RESULTS_DIRNAME / "trials").iterdir():
            if not trial_path.is_dir():
                continue
            tdir = traj / "trials" / trial_path.name
            assert (tdir / "messages.jsonl").is_file()
            assert (tdir / "nika.jsonl").is_file()
            assert (tdir / "run.json").is_file()
            assert (tdir / "ground_truth.json").is_file()
            assert (tdir / "eval_metrics.json").is_file()

        packed_meta = yaml.safe_load(
            (package / METADATA_FILENAME).read_text(encoding="utf-8")
        )
        assert packed_meta["info"]["name"] == "E2E Mock Agent"
        assert packed_meta["agent"]["model"] == "mock-v1"
        assert packed_meta["agent"]["framework"] == "mock"
        assert packed_meta["agent"]["tags"] == ["e2e", "mock"]

        metrics = json.loads(
            (package / RESULTS_DIRNAME / METRICS_FILENAME).read_text(encoding="utf-8")
        )
        assert metrics["n_trials_expected"] == 2
        assert metrics["n_trials_present"] == 2
        assert metrics["n_success"] == 1
        assert metrics["n_agent_failed"] == 1
        assert metrics["mean_rca_f1"] == pytest.approx(0.5)
        assert metrics["primary_metric"] == primary
        if primary == "utility":
            assert metrics["main_score"] == -12.5

        confusion = json.loads(
            (package / RESULTS_DIRNAME / "rca_confusion.json").read_text(
                encoding="utf-8"
            )
        )
        assert confusion["n_missing_prediction"] == 1
        assert len(confusion["pairs"]) == 1
        assert confusion["pairs"][0]["gt"] == "link_down"
        assert confusion["pairs"][0]["predicted"] == "link_down"
        assert confusion["pairs"][0]["count"] == 1

        trial_dirs = sorted((package / RESULTS_DIRNAME / "trials").iterdir())
        assert len(trial_dirs) == 2
        results = [json.loads((d / "result.json").read_text()) for d in trial_dirs]
        by_outcome = {result["outcome"]: result for result in results}
        assert by_outcome["success"]["gt_fault_types"] == ["link_down"]
        assert by_outcome["success"]["predicted_fault_types"] == ["link_down"]
        assert by_outcome["agent_failed"]["predicted_fault_types"] is None

        report = validate_leaderboard_submission(package)
        assert report.ok, report.errors
        assert report.audit
        expected_score = -12.5 if primary == "utility" else 0.5
        assert report.audit["scores"][f"{primary}_submitted"] == expected_score
        assert report.audit["scores"][f"{primary}_audited"] == expected_score
        if primary == "utility":
            result = by_outcome["success"]
            assert result["metrics"].pop(primary) == -25.0
            _write_json(
                package
                / RESULTS_DIRNAME
                / "trials"
                / result["trial_id"]
                / "result.json",
                result,
            )
            report = validate_leaderboard_submission(package)
            assert not report.ok and "utility" in report.render_text()

    def test_cli_template_then_submit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, submission_remotes
    ) -> None:
        _, result_dir = run_mini_release(
            tmp_path,
            monkeypatch,
            outcomes=("success",),
            version="lb-cli-e2e",
            max_steps=None,
        )
        runner = CliRunner()
        staging = result_dir / "submission"
        template_result = runner.invoke(
            app,
            ["leaderboard", "template", "-o", str(staging)],
        )
        assert template_result.exit_code == 0, template_result.output
        assert (staging / METADATA_FILENAME).is_file()
        assert (staging / README_FILENAME).is_file()
        assert "leaderboard submit" in template_result.output

        _fill_staging(
            staging,
            name="CLI E2E Agent",
            tools=["task_mcp_server"],
            skills=[],
            optimization_methods=[],
            tags=["cli"],
            extra={},
        )

        submit_result = runner.invoke(
            app,
            [
                "leaderboard",
                "submit",
                "--result_dir",
                str(result_dir),
                "--submission",
                str(staging),
            ],
        )
        assert submit_result.exit_code == 0, submit_result.output
        assert "Packed scores package:" in submit_result.output
        assert "Opened GitHub pull request:" in submit_result.output
        assert "Opened HF trajectories PR:" in submit_result.output

        packages = [p for p in result_dir.glob("*_mock_mock_v1") if p.is_dir()]
        assert len(packages) == 1
        package = packages[0]
        assert (package.parent / f"{package.name}_trajectories").is_dir()
