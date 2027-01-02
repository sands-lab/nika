"""Each leaderboard test edits its own copy of the sealed release."""

import shutil
from pathlib import Path
from unittest.mock import create_autospec

import pytest

from nika.release.catalog import load_release_from_dir
from tests.leaderboard.helpers import _freeze_mini_release


@pytest.fixture(scope="package")
def frozen_release(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("leaderboard")
    return _freeze_mini_release(root, version="lb-mini", n_trials=2).root


@pytest.fixture
def mini_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, frozen_release: Path):
    releases = tmp_path / "releases"
    monkeypatch.setattr("nika.release.catalog.RELEASES_DIR", releases)
    root = shutil.copytree(frozen_release, releases / frozen_release.name)
    return load_release_from_dir(root, split="dev")


@pytest.fixture
def submission_remotes(monkeypatch: pytest.MonkeyPatch):
    """Exercise real packaging and file copies without contacting either service."""
    from nika.workflows.leaderboard import submit

    gh = create_autospec(submit.gh, spec_set=True)
    hf = create_autospec(submit.hf, spec_set=True)
    gh.GitHubCliError = submit.gh.GitHubCliError
    hf.HuggingFaceCliError = submit.hf.HuggingFaceCliError

    def clone(url, dest, *, depth=1):
        (dest / ".git").mkdir(parents=True)

    gh.git_clone.side_effect = clone
    gh.can_push.return_value = True
    gh.git_commit.return_value = True
    gh.current_login.return_value = "tester"
    gh.clone_url_for_repo.side_effect = lambda repo: f"mock://{repo}"
    gh.create_pull_request.return_value = (
        "https://github.com/sands-lab/nika-leaderboard/pull/1"
    )
    hf.upload_folder_create_pr.return_value.pr_url = (
        "https://huggingface.co/datasets/nika-bench/nika-trajectories/discussions/1"
    )
    hf.upload_folder_create_pr.return_value.pr_num = 1
    monkeypatch.setattr(submit, "gh", gh)
    monkeypatch.setattr(submit, "hf", hf)
    return gh, hf
