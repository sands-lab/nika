"""Engine-side trial grading: submission + ground truth -> ``Scores``."""

from __future__ import annotations

import json
from pathlib import Path

from nika.engine_protocol import Scores
from nika.evaluator.score_status import (
    ScoreStatus,
    null_scores,
    resolve_score_status,
    scores_for_status,
)
from nika.evaluator.scoring import (
    SCORING_ID,
    GradingError,
    score_detection,
    score_rca,
)
from nika.utils.logger import system_logger
from nika.utils.session_artifacts import GROUND_TRUTH_FILENAME, SUBMISSION_FILENAME

logger = system_logger


def generic_eval(gt, submission):
    """Score detection and pair-based RCA from structured ``gt`` and ``submission``."""
    detection_score = score_detection(submission, gt)
    return {
        "detection_score": detection_score,
        **score_rca(submission, gt),
    }


def grade_session(
    *,
    gt: dict | None,
    submission: dict | None,
    infra_evidence: bool = False,
    has_ground_truth: bool | None = None,
) -> tuple[dict, ScoreStatus, str | None]:
    """Return ``(scores, score_status, error)`` for one answer."""
    gt_present = has_ground_truth if has_ground_truth is not None else gt is not None
    if submission is None:
        status = resolve_score_status(
            has_submission=False,
            infra_evidence=infra_evidence,
            has_ground_truth=gt_present,
        )
        error = None
        if status == "infra_error":
            error = (
                "no ground truth and no submission"
                if not gt_present
                else "infrastructure failure before the agent submitted"
            )
        return scores_for_status(status), status, error
    if not gt_present or gt is None:
        return dict(null_scores()), "grading_error", "no ground truth"
    try:
        return generic_eval(gt, submission), "scored", None
    except Exception as exc:  # noqa: BLE001 - recorded as grading_error
        return dict(null_scores()), "grading_error", f"{type(exc).__name__}: {exc}"


def read_ground_truth(session_dir: Path) -> dict:
    """Return the trial's ground truth; raise when it is missing or malformed."""
    gt = json.loads((session_dir / GROUND_TRUTH_FILENAME).read_text(encoding="utf-8"))
    if not isinstance(gt, dict):
        raise GradingError("ground_truth.json is not an object")
    return gt


def ground_truth_readable(session_dir: Path) -> bool:
    try:
        read_ground_truth(session_dir)
    except (json.JSONDecodeError, OSError, GradingError):
        return False
    return True


def grade_trial(trial_dir: str | Path, *, infra_evidence: bool = False) -> Scores:
    """Grade the trial files with this engine's scorer."""
    trial_dir = Path(trial_dir)
    submission_path = trial_dir / SUBMISSION_FILENAME
    submission = None
    if submission_path.is_file():
        try:
            submission = json.loads(submission_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            # Corrupt submission file: present, but grading will fail.
            submission = {}
    else:
        logger.error(f"Submission file not found: {submission_path}")

    try:
        gt = read_ground_truth(trial_dir)
    except (json.JSONDecodeError, OSError, GradingError) as exc:
        logger.error(f"Ground truth unreadable in {trial_dir}: {exc}")
        scores, status, _error = grade_session(
            gt=None,
            submission=submission,
            infra_evidence=infra_evidence,
            has_ground_truth=False,
        )
        error = f"ground truth unreadable: {exc}"
    else:
        scores, status, error = grade_session(
            gt=gt,
            submission=submission,
            infra_evidence=infra_evidence,
        )
    return Scores(status=status, scoring_id=SCORING_ID, metrics=scores, error=error)
