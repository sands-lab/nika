"""Build ``TrialResult`` records from finished session/trial directories.

Shared by leaderboard packing (release-driven, every expected trial must be
present) and offline eval reporting (discovery-driven, scans whatever landed).
Both paths must derive outcome, fault types, and metrics identically so their
aggregates cannot disagree.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from nika.engine_protocol import extract_trial_metrics
from nika.evaluator.score_status import (
    SCORE_STATUSES,
    ScoreStatus,
    infer_score_status_from_artifacts,
)
from nika.evaluator.validity import detect_trial_validity, read_optional_artifact
from nika.utils.errors import NikaLeaderboardError
from nika.utils.session_artifacts import (
    EVAL_METRICS_FILENAME,
    GROUND_TRUTH_FILENAME,
    RUN_FILENAME,
    SUBMISSION_FILENAME,
    trial_environment,
)
from nika.workflows.leaderboard.schema import TrialResult

VALID_OUTCOMES = frozenset({"success", "agent_failed"})


class TrialResultError(NikaLeaderboardError, ValueError):
    """A trial directory cannot be read as a scored trial result."""


class ScoringMismatch(TrialResultError):
    """A recorded score belongs to another rubric."""


def read_json_object(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TrialResultError(f"Expected JSON object at {path}")
    return data


def fault_types_from_root_causes(raw: Any) -> list[str] | None:
    """Unique fault_type values from a root_causes list, preserving order."""
    if not isinstance(raw, list):
        return None
    names: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        fault_type = str(item.get("fault_type") or "").strip()
        if fault_type and fault_type not in names:
            names.append(fault_type)
    return names or None


def gt_fault_types(session_dir: Path, *, failure: str) -> list[str]:
    gt = read_optional_artifact(session_dir / GROUND_TRUTH_FILENAME)
    return fault_types_from_root_causes(gt.get("root_causes")) or [failure]


def predicted_fault_types(session_dir: Path) -> list[str] | None:
    submission = read_optional_artifact(session_dir / SUBMISSION_FILENAME)
    return fault_types_from_root_causes(submission.get("root_causes"))


def resolve_trial_score_status(
    session_dir: Path, *, run_meta: dict[str, Any], scoring_id: str | None
) -> ScoreStatus:
    """Check the rubric of a grade, including when a trial ended mid-write."""
    status = run_meta.get("score_status")
    if status is None:
        has_ground_truth = (session_dir / GROUND_TRUTH_FILENAME).is_file()
        status = infer_score_status_from_artifacts(
            has_submission=(session_dir / SUBMISSION_FILENAME).is_file(),
            run_meta=run_meta,
            grading_failed=not has_ground_truth,
            has_ground_truth=has_ground_truth,
        )
    if status not in SCORE_STATUSES:
        raise TrialResultError(f"Invalid score_status {status!r} under {session_dir}")
    recorded = run_meta.get("scoring_id")
    if scoring_id is not None and (status == "scored" or "scoring_id" in run_meta):
        if recorded != scoring_id:
            raise ScoringMismatch(
                f"Trial {session_dir.name} scoring_id {recorded!r} does not match the release {scoring_id!r}"
            )
    return status


def _topology_counts(run_meta: dict[str, Any]) -> dict[str, int | None]:
    """Use recorded counts or count deployed machines outside the telemetry network."""
    metadata = trial_environment(run_meta).get("metadata") or {}
    counts = dict(metadata.get("topology_counts") or {})
    inventory = metadata.get("machine_identities")
    if counts.get("node_count") is None and isinstance(inventory, dict) and inventory:
        telemetry = metadata.get("telemetry") or {}
        management = (
            {telemetry.get("collector"), telemetry.get("switch")}
            if isinstance(telemetry, dict)
            else set()
        )
        counts["node_count"] = len(set(inventory) - management)
    return counts


def trial_result_from_dir(
    *,
    trial_id: str,
    case_key: str,
    trial_index: int,
    scenario: str,
    failure: str,
    session_dir: Path,
    scoring_id: str | None = None,
) -> TrialResult:
    """Read one trial directory into a ``TrialResult``.

    Raises ``TrialResultError`` when ``run.json`` carries no usable outcome.
    """
    run_meta = read_json_object(session_dir / RUN_FILENAME)
    outcome = str(run_meta.get("outcome") or "")
    if outcome not in VALID_OUTCOMES:
        raise TrialResultError(
            f"Trial {trial_id} has invalid outcome {outcome!r} under {session_dir}"
        )
    metrics_path = session_dir / EVAL_METRICS_FILENAME
    metrics = (
        extract_trial_metrics(read_json_object(metrics_path))
        if metrics_path.is_file()
        else {}
    )
    score_status = resolve_trial_score_status(
        session_dir, run_meta=run_meta, scoring_id=scoring_id
    )
    validity = detect_trial_validity(
        session_dir, run_meta=run_meta, score_status=score_status
    )

    counts = _topology_counts(run_meta)
    return TrialResult.model_validate(
        dict(
            trial_id=trial_id,
            case_key=case_key,
            trial_index=trial_index,
            scenario=scenario,
            failure=failure,
            node_count=counts.get("node_count"),
            link_count=counts.get("link_count"),
            outcome=outcome,
            score_status=score_status,
            metrics=metrics,
            gt_fault_types=gt_fault_types(session_dir, failure=failure),
            predicted_fault_types=predicted_fault_types(session_dir),
            validity_flags=validity.flags,
        )
    )
