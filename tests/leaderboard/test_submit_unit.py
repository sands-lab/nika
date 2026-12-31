"""Unit tests for leaderboard submit (mocked gh/git)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from nika.release.hf_remote import (
    remote_trajectories_relpath,
)
from nika.workflows.leaderboard.pack import LeaderboardPackError
from nika.workflows.leaderboard.remote import (
    remote_submission_relpath,
    submission_branch_name,
)
from nika.workflows.leaderboard.submit import (
    LeaderboardSubmitError,
    _submit_packed_package,
    submit_leaderboard_package,
)
from nika.workflows.leaderboard.validate import LeaderboardValidateError

pytestmark = pytest.mark.contract


@pytest.fixture
def package(tmp_path: Path) -> Path:
    """Write a package that submit can path-resolve (skip_validate=True)."""
    root = tmp_path / "20260101_unit_agent"
    version = "0.2.0"
    root.mkdir()
    (root / "metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "info": {"name": "Unit Agent", "authors": "CI"},
                "agent": {
                    "model": "mock",
                    "framework": "mock",
                    "tools": [],
                    "skills": [],
                    "optimization_methods": [],
                    "tags": [],
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (root / "README.md").write_text("# Unit Agent\n", encoding="utf-8")
    results = root / "results"
    results.mkdir()
    (results / "identity.yaml").write_text(
        yaml.safe_dump(
            {
                "benchmark": {
                    "id": "nika-bench",
                    "version": version,
                    "ref": f"nika-bench@{version}",
                    "split": "test",
                    "case_count": 1,
                    "n_trials": 1,
                    "scoring_id": "rule-based",
                    "leaderboard_primary": "rca_f1",
                },
                "run": {
                    "run_id": "run-1",
                    "official": True,
                    "agent_type": "mock",
                    "model": "mock",
                    "case_timeout_sec": 2400,
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (results / "metrics.json").write_text("{}\n", encoding="utf-8")
    trial = results / "trials" / "case__t01"
    trial.mkdir(parents=True)
    (trial / "result.json").write_text("{}\n", encoding="utf-8")
    return root


def test_submit_pack_failure_stops_before_remote(
    tmp_path: Path, submission_remotes
) -> None:
    gh, hf = submission_remotes
    with (
        patch(
            "nika.workflows.leaderboard.submit.pack_leaderboard_submission",
            side_effect=LeaderboardPackError("not an official run"),
        ),
        pytest.raises(LeaderboardSubmitError, match="pack failed"),
    ):
        submit_leaderboard_package(
            tmp_path / "results", submission_dir=tmp_path / "submission"
        )
    gh.ensure_gh_auth.assert_not_called()
    hf.ensure_hf_auth.assert_not_called()


def test_remote_path_helpers() -> None:
    assert remote_submission_relpath("0.2.0", "20260101_unit") == (
        "submissions/0.2.0/20260101_unit"
    )
    assert submission_branch_name("20260101_unit") == "submission/20260101_unit"
    assert remote_trajectories_relpath("0.2.0", "20260101_unit") == (
        "trajectories/0.2.0/20260101_unit"
    )
    assert remote_trajectories_relpath("0.2.0", "20260101_unit_trajectories") == (
        "trajectories/0.2.0/20260101_unit"
    )
    with pytest.raises(ValueError):
        remote_submission_relpath("../x", "y")


def test_submit_hf_only(package: Path, submission_remotes) -> None:
    gh, hf = submission_remotes
    traj = package.with_name(package.name + "_trajectories")
    traj.mkdir()
    (traj / "metadata.yaml").write_bytes((package / "metadata.yaml").read_bytes())
    (traj / "README.md").write_text("# Unit\n")
    identity = yaml.safe_load((package / "results/identity.yaml").read_text())
    identity.update(
        created_at="2026-01-01T00:00:00+00:00",
        scores_package=package.name,
        trajectories_relpath="trajectories/0.2.0/20260101_unit_agent",
    )
    (traj / "identity.yaml").write_text(yaml.safe_dump(identity, sort_keys=False))
    (traj / "trials").mkdir()

    upload = hf.upload_folder_create_pr
    upload.return_value.pr_num = 7
    upload.return_value.pr_url = (
        "https://huggingface.co/datasets/nika-bench/nika-trajectories/discussions/7"
    )
    result = _submit_packed_package(
        package, skip_validate=True, skip_github=True, trajectories_dir=traj
    )
    gh.ensure_gh_auth.assert_not_called()
    upload.assert_called_once()
    assert "#submission-rules" in upload.call_args.kwargs["commit_description"]
    assert result.pr_url is None
    assert result.trajectories_pr_num == 7
    assert result.trajectories_remote_path == identity["trajectories_relpath"]


def test_submit_requires_auth(package, submission_remotes) -> None:
    gh, _ = submission_remotes
    gh.ensure_gh_auth.side_effect = gh.GitHubCliError("not authenticated")
    with pytest.raises(LeaderboardSubmitError, match="not authenticated"):
        _submit_packed_package(package, skip_validate=True, skip_trajectories=True)
    gh.git_clone.assert_not_called()


def test_submit_validate_failure(tmp_path: Path) -> None:
    pkg = tmp_path / "bad_pkg"
    pkg.mkdir()
    (pkg / "README.md").write_text("x\n", encoding="utf-8")
    with pytest.raises(LeaderboardValidateError):
        _submit_packed_package(pkg, skip_validate=False, skip_trajectories=True)


@pytest.mark.parametrize(
    "can_push, body",
    [(True, None), (True, "Custom summary"), (False, None)],
)
def test_submit_direct_or_fork_opens_pr(
    package: Path, submission_remotes, can_push: bool, body: str | None
) -> None:
    gh, _ = submission_remotes
    gh.can_push.return_value = can_push
    gh.ensure_fork.return_value = "tester/nika-leaderboard"
    work = package.parent / "work"
    result = _submit_packed_package(
        package,
        skip_validate=True,
        skip_trajectories=True,
        draft=can_push,
        body=body,
        work_dir=work,
    )

    upstream = "sands-lab/nika-leaderboard"
    remote = "origin" if can_push else "mock://tester/nika-leaderboard"
    branch = "submission/20260101_unit_agent"
    head = branch if can_push else f"tester:{branch}"
    if can_push:
        gh.ensure_fork.assert_not_called()
    else:
        gh.ensure_fork.assert_called_once_with(upstream)
    gh.git_clone.assert_called_once_with(f"mock://{upstream}", work, depth=1)
    gh.git_checkout_new_branch.assert_called_once_with(work, branch)
    gh.git_push.assert_called_once_with(work, branch=branch, remote=remote)
    gh.create_pull_request.assert_called_once()
    pr = gh.create_pull_request.call_args.kwargs
    assert pr["body"].startswith(body or "## Leaderboard submission")
    assert pr["body"].count("#submission-rules") == 1
    assert pr["draft"] is can_push
    assert pr["labels"] == ("leaderboard-submit",)
    assert pr["head"] == result.head == head
    assert result.used_fork is (not can_push)
    assert result.remote_path == "submissions/0.2.0/20260101_unit_agent"
    assert result.branch == branch
    assert result.pr_url.endswith("/pull/1")
    assert (work / result.remote_path / "metadata.yaml").is_file()


def test_hf_auth_failure_stops_before_github(package: Path, submission_remotes) -> None:
    gh, hf = submission_remotes
    package.with_name(package.name + "_trajectories").mkdir()
    hf.ensure_hf_auth.side_effect = hf.HuggingFaceCliError("expired token")
    with pytest.raises(LeaderboardSubmitError, match="expired token"):
        _submit_packed_package(package, skip_validate=True)
    gh.git_clone.assert_not_called()
    gh.create_pull_request.assert_not_called()


def test_hf_upload_failure_reports_existing_github_pr(
    package: Path, submission_remotes
) -> None:
    gh, hf = submission_remotes
    package.with_name(package.name + "_trajectories").mkdir()
    gh.create_pull_request.return_value = (
        "https://github.com/sands-lab/nika-leaderboard/pull/42"
    )
    hf.upload_folder_create_pr.side_effect = hf.HuggingFaceCliError(
        "upload interrupted"
    )
    with pytest.raises(LeaderboardSubmitError, match="upload interrupted") as exc:
        _submit_packed_package(package, skip_validate=True)
    gh.create_pull_request.assert_called_once()
    assert gh.create_pull_request.return_value in str(exc.value)
    assert "--skip-github" in str(exc.value)
