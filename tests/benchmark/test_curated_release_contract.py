"""Contract tests for the curated 0.2.0 test-split fixture (no Docker)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from nika.workflows.benchmark.run import run_benchmark_from_release
from nika.workflows.benchmark.trials import (
    expand_trials,
    is_valid_trial,
    trial_dir,
    trial_outcome,
)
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
from nika.workflows.leaderboard.validate_trajectories import validate_trajectory_package
from tests.benchmark.curated import (
    CURATED_VERSION,
    case_identity,
    freeze_curated_release,
    load_curated_cases,
)
from tests.benchmark.trial_helpers import finalize_ready_timeout
from tests.leaderboard.helpers import _fill_staging, _write_mocked_trial

pytestmark = pytest.mark.contract


def test_curated_rows_are_subset_of_0_2_0_test_split(published_release) -> None:
    curated = load_curated_cases()
    assert len(curated) == 3

    release_cases = published_release("0.2.0", "test").cases
    release_ids = {case_identity(row) for row in release_cases}
    for row in curated:
        assert case_identity(row) in release_ids, (
            f"curated row not in 0.2.0 test.yaml: "
            f"{row.get('scenario')} / {row.get('failure')} / {row.get('topo_size')}"
        )


def _successful_trial(trial, *, result_dir, release_meta=None, **kwargs):
    _write_mocked_trial(
        trial_dir(Path(result_dir), trial.case_key, trial.trial_index),
        trial_id=trial.trial_id,
        trial_index=trial.trial_index,
        case_key=trial.case_key,
        scenario=trial.task.scenario,
        failure="+".join(trial.task.faults),
        release_meta=release_meta,
    )


@pytest.fixture
def run_curated(tmp_path: Path, monkeypatch):
    releases_root = tmp_path / "releases"
    release = freeze_curated_release(releases_root / CURATED_VERSION, n_trials=1)
    assert release.case_count == 3 and release.n_trials == 1
    result_dir = tmp_path / "results"
    monkeypatch.setattr("nika.release.catalog.RELEASES_DIR", releases_root)
    monkeypatch.setattr(
        "nika.metrics.run_progress.benchmark_runs_dir",
        lambda: tmp_path / "benchmark_runs",
    )

    def run(worker, *, batch_size, case_timeout):
        with (
            patch("nika.release.catalog.verify_local_release_tasks"),
            patch(
                "nika.workflows.benchmark.worker_pool.run_trial_with_timeout",
                side_effect=worker,
            ),
        ):
            run_benchmark_from_release(
                release_ref=CURATED_VERSION,
                split="dev",
                agent_type="mock",
                llm_provider=None,
                model="mock-v1",
                max_steps=10,
                batch_size=batch_size,
                result_dir=str(result_dir),
                case_timeout=case_timeout,
                continue_on_error=True,
                check_images=False,
                release=release,
            )
        trials = expand_trials(release.cases, release.n_trials)
        assert len(trials) == 3
        outcomes = {}
        for trial in trials:
            path = trial_dir(result_dir, trial.case_key, trial.trial_index)
            assert is_valid_trial(path), path
            outcomes[trial.trial_id] = trial_outcome(path)
        return result_dir, outcomes

    return run


def test_curated_freeze_pack_validate(run_curated):
    result_dir, outcomes = run_curated(_successful_trial, batch_size=2, case_timeout=0)
    assert set(outcomes.values()) == {"success"}
    staging = write_submission_templates(result_dir / "submission")
    _fill_staging(staging, name="Curated Mock Agent")
    package = pack_leaderboard_submission(result_dir, submission_dir=staging).scores_dir
    assert package.name.endswith("_mock_mock_v1")
    assert (package / METADATA_FILENAME).is_file()
    assert (package / README_FILENAME).is_file()
    assert (package / RESULTS_DIRNAME / IDENTITY_FILENAME).is_file()
    assert (package / RESULTS_DIRNAME / METRICS_FILENAME).is_file()
    report = validate_leaderboard_submission(package)
    assert report.ok, report.errors
    traj = package.parent / f"{package.name}_trajectories"
    assert traj.is_dir()
    traj_report = validate_trajectory_package(traj, scores_dir=package)
    assert traj_report.ok, traj_report.errors


def test_curated_timeout_continues_remaining(run_curated):
    timed_out = None

    def flaky_trial(trial, **kwargs):
        nonlocal timed_out
        if timed_out is not None:
            return _successful_trial(trial, **kwargs)
        timed_out = trial.trial_id
        err = RuntimeError(
            f"[{trial.trial_id}] case exceeded --case-timeout (1s) and was killed."
        )
        finalize_ready_timeout(
            trial,
            Path(kwargs["result_dir"]),
            err,
            agent_start={
                "event": "agent_start",
                "timestamp": "2026-09-26T00:00:00+00:00",
            },
            message={"event": "tool_start", "timestamp": "2026-09-26T00:00:01+00:00"},
        )
        raise err

    _, outcomes = run_curated(flaky_trial, batch_size=1, case_timeout=1)
    assert timed_out in outcomes
    for trial_id, outcome in outcomes.items():
        assert outcome == ("agent_failed" if trial_id == timed_out else "success")
