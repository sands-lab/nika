"""Freeze the files consumed by scoring and trajectory publication."""

import hashlib
import shutil
from pathlib import Path

from nika.workflows.leaderboard.schema import (
    TRAJECTORY_OPTIONAL_SUCCESS_FILE,
    TRAJECTORY_REQUIRED_FILES,
    TRIALS_DIRNAME,
)


def _trial_files(trial_ids: set[str]):
    for trial_id in trial_ids:
        for name in (*TRAJECTORY_REQUIRED_FILES, TRAJECTORY_OPTIONAL_SUCCESS_FILE):
            yield Path(TRIALS_DIRNAME) / trial_id / name


def verify_snapshot(run: Path, snapshot: Path, trial_ids: set[str]):
    def digest(path):
        if not path.is_file():
            return None
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").digest()

    for relative in _trial_files(trial_ids):
        if digest(run / relative) != digest(snapshot / relative):
            raise OSError(f"Trial changed during packaging: {relative}")


def snapshot_trials(root: Path, snapshot: Path, trial_ids: set[str]):
    trials = root / TRIALS_DIRNAME
    if trials.is_dir():
        trial_ids.update(path.name for path in trials.iterdir() if path.is_dir())
    for relative in _trial_files(trial_ids):
        src = root / relative
        if src.is_file():
            (snapshot / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, snapshot / relative)
