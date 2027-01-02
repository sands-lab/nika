"""Exercise the release runner, trace sealing and both submission destinations."""

import json
from pathlib import Path

import pytest

from nika.release.catalog import load_run_record
from nika.workflows.leaderboard.meta_input import write_submission_templates
from nika.workflows.leaderboard.submit import submit_leaderboard_package
from tests.leaderboard.helpers import _fill_staging, run_mini_release

pytestmark = pytest.mark.contract


def test_release_submit_packs_validates_and_opens_prs(
    tmp_path: Path, monkeypatch, submission_remotes
) -> None:
    gh, hf = submission_remotes
    gh.create_pull_request.return_value = (
        "https://github.com/sands-lab/nika-leaderboard/pull/99"
    )
    release, result_dir = run_mini_release(
        tmp_path, monkeypatch, outcomes=("success", "success")
    )
    assert load_run_record(result_dir) is not None
    run_files = list((result_dir / "trials").glob("*/run.json"))
    assert len(run_files) == release.n_trials
    for run_file in run_files:
        assert json.loads(run_file.read_text())["trace_seal"]

    staging = write_submission_templates(result_dir / "submission")
    _fill_staging(staging, name="Submit Mock Agent")
    result = submit_leaderboard_package(
        result_dir,
        submission_dir=staging,
        skip_validate=True,
        work_dir=tmp_path / "submit-work",
    )

    slug = "mock_mock_v1"
    package_name = result.package_dir.name
    assert package_name.endswith(f"_{slug}")
    assert result.pr_url.endswith("/pull/99")
    assert result.remote_path.endswith(f"/{package_name}")
    assert result.branch == f"submission/{package_name}"
    assert result.trajectories_pr_url is not None
    assert result.trajectories_remote_path == (
        f"trajectories/{release.version}/{package_name}"
    )
    hf.upload_folder_create_pr.assert_called_once()
    assert (
        hf.upload_folder_create_pr.call_args.kwargs["path_in_repo"]
        == result.trajectories_remote_path
    )
