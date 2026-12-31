"""Validate Hugging Face trajectory packages paired with scores submissions."""

from __future__ import annotations

from pathlib import Path

from nika.evaluator.score_status import ScoreStatus
from nika.evaluator.validity import (
    FAULT_ABSENT_AT_CLEANUP,
    detect_trial_validity,
    has_agent_trace,
)
from nika.release.official import ReleaseSource
from nika.workflows.leaderboard.issues import (
    IssueCollector,
    ValidationIssue,
    ValidationReport,
)
from nika.workflows.leaderboard.package_reader import (
    load_identity,
    load_json,
    read_package_identity,
)
from nika.workflows.leaderboard.release_check import (
    check_trial_engine,
    coverage_issues,
    load_reference,
    run_commit_changes,
    submission_trials,
)
from nika.workflows.leaderboard.schema import (
    IDENTITY_FILENAME,
    RESULTS_DIRNAME,
    TRAJECTORIES_DIR_SUFFIX,
    TRAJECTORY_FORBIDDEN_NAME_FRAGMENTS,
    TRAJECTORY_OPTIONAL_SUCCESS_FILE,
    TRAJECTORY_REQUIRED_FILES,
    TRIAL_RESULT_FILENAME,
    TRIALS_DIRNAME,
    PackageIdentity,
    TrialResult,
    resolve_repo_path,
)
from nika.workflows.leaderboard.secrets import (
    scan_trajectory_package_dir,
)
from nika.workflows.leaderboard.trial_results import (
    TrialResultError,
    read_json_object,
    resolve_trial_score_status,
)


def sibling_trajectories_dir(scores_dir: str | Path) -> Path:
    """Return the default sibling trajectories directory for a scores package."""
    root = resolve_repo_path(scores_dir)
    return root.parent / f"{root.name}{TRAJECTORIES_DIR_SUFFIX}"


def _path_is_forbidden(rel: str) -> bool:
    lowered = rel.lower().replace("\\", "/")
    return any(
        fragment.lower() in lowered for fragment in TRAJECTORY_FORBIDDEN_NAME_FRAGMENTS
    )


def _read_trajectories(
    root: Path, identity: PackageIdentity, issues: IssueCollector, *, pinned: bool
) -> tuple[set[str], dict[str, ScoreStatus]]:
    trials_root = root / TRIALS_DIRNAME
    statuses = {}
    present_ids: set[str] = set()
    for trial_dir_path in sorted(p for p in trials_root.iterdir() if p.is_dir()):
        trial_id = trial_dir_path.name
        present_ids.add(trial_id)
        if not has_agent_trace(trial_dir_path / "messages.jsonl"):
            issues.add(
                "ERROR_EMPTY_TRACE",
                f"{trial_id}/messages.jsonl has no agent trajectory",
            )
        if FAULT_ABSENT_AT_CLEANUP in detect_trial_validity(trial_dir_path).flags:
            issues.add("WARNING_FAULT_ABSENT", f"{trial_id}: {FAULT_ABSENT_AT_CLEANUP}")
        for name in TRAJECTORY_REQUIRED_FILES:
            path = trial_dir_path / name
            if not path.is_file():
                issues.add(
                    "ERROR_TRAJECTORY_INVALID",
                    f"missing {trial_dir_path.relative_to(root).as_posix()}/{name}",
                )

        run_path = trial_dir_path / "run.json"
        outcome = ""
        if run_path.is_file():
            try:
                run_meta = read_json_object(run_path)
                if pinned:
                    check_trial_engine(
                        run_meta, identity.run.model_dump(), trial_id, issues
                    )
                statuses[trial_id] = resolve_trial_score_status(
                    trial_dir_path,
                    run_meta=run_meta,
                    scoring_id=identity.benchmark.scoring_id,
                )
                outcome = str(run_meta.get("outcome") or "")
            except (OSError, ValueError, RecursionError, TrialResultError) as exc:
                issues.add(
                    "ERROR_TRAJECTORY_INVALID", f"invalid {trial_id}/run.json: {exc}"
                )

        submission = trial_dir_path / TRAJECTORY_OPTIONAL_SUCCESS_FILE
        if outcome == "success" and not submission.is_file():
            issues.add(
                "ERROR_TRAJECTORY_INVALID",
                f"missing {trial_id}/{TRAJECTORY_OPTIONAL_SUCCESS_FILE} "
                "(required when outcome=success)",
            )

        for path in trial_dir_path.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            if _path_is_forbidden(rel):
                issues.add("ERROR_TRAJECTORY_FORBIDDEN_FILE", rel)

    return present_ids, statuses


def _compare_trials(
    scores_trials: Path,
    trials_root: Path,
    present_ids: set[str],
    statuses: dict[str, ScoreStatus],
    issues: IssueCollector,
) -> None:
    score_ids: set[str] = set()
    for trial_dir_path in scores_trials.iterdir():
        if not trial_dir_path.is_dir():
            continue
        result_path = trial_dir_path / TRIAL_RESULT_FILENAME
        if not result_path.is_file():
            continue
        try:
            trial = TrialResult.model_validate(load_json(result_path), by_name=False)
        except (OSError, ValueError, RecursionError) as exc:
            issues.add(
                "ERROR_PACKAGE_PAIR_MISMATCH",
                f"invalid {trial_dir_path.name}/{TRIAL_RESULT_FILENAME}: {exc}",
            )
            continue
        score_ids.add(trial.trial_id)
        if trial.trial_id not in present_ids:
            continue
        if trial.score_status != statuses.get(trial.trial_id):
            issues.add(
                "ERROR_PACKAGE_PAIR_MISMATCH",
                f"{trial.trial_id}: score_status differs from paired trajectories",
            )
        metrics_path = trials_root / trial.trial_id / "eval_metrics.json"
        if metrics_path.is_file():
            from nika.engine_protocol import (
                extract_trial_metrics,
            )

            try:
                recorded = extract_trial_metrics(load_json(metrics_path))
            except (OSError, ValueError, RecursionError, TypeError) as exc:
                issues.add(
                    "ERROR_TRAJECTORY_INVALID",
                    f"invalid {trial.trial_id}/eval_metrics.json: {exc}",
                )
            else:
                if trial.metrics != recorded:
                    issues.add(
                        "ERROR_PACKAGE_PAIR_MISMATCH",
                        f"{trial.trial_id}: scores metrics differ from paired trajectories",
                    )
    if score_ids != present_ids:
        issues.add(
            "ERROR_PACKAGE_PAIR_MISMATCH",
            "trial set differs between scores and trajectories packages",
        )


def _compare_sibling(
    scores_root: Path,
    identity: PackageIdentity,
    trials_root: Path,
    present_ids: set[str],
    statuses: dict[str, ScoreStatus],
    issues: IssueCollector,
) -> None:
    scores_identity_path = scores_root / RESULTS_DIRNAME / IDENTITY_FILENAME
    if not scores_identity_path.is_file():
        issues.add(
            "ERROR_PACKAGE_PAIR_MISMATCH",
            f"scores package missing {RESULTS_DIRNAME}/{IDENTITY_FILENAME}",
        )
        return
    try:
        scores_identity = load_identity(scores_identity_path)
    except (OSError, ValueError, RecursionError) as exc:
        issues.add("ERROR_PACKAGE_PAIR_MISMATCH", f"invalid scores identity: {exc}")
        return
    if scores_identity.benchmark != identity.benchmark:
        issues.add(
            "ERROR_PACKAGE_PAIR_MISMATCH",
            "trajectories benchmark identity does not match scores package",
        )
    scores_provenance = scores_identity.run.provenance
    trajectory_provenance = identity.run.provenance
    if (scores_provenance.engine if scores_provenance else None) != (
        trajectory_provenance.engine if trajectory_provenance else None
    ):
        issues.add(
            "ERROR_PACKAGE_PAIR_MISMATCH",
            "Engine provenance differs between scores and trajectories",
        )
    if scores_identity.run.run_id != identity.run.run_id:
        issues.add(
            "ERROR_PACKAGE_PAIR_MISMATCH",
            "trajectories run.run_id does not match scores package",
        )
    if identity.scores_package and identity.scores_package != scores_root.name:
        issues.add(
            "ERROR_PACKAGE_PAIR_MISMATCH",
            f"scores_package {identity.scores_package!r} != "
            f"scores dirname {scores_root.name!r}",
        )
    if (
        scores_identity.trajectories_relpath
        and identity.trajectories_relpath
        and scores_identity.trajectories_relpath != identity.trajectories_relpath
    ):
        issues.add(
            "ERROR_PACKAGE_PAIR_MISMATCH",
            "trajectories_relpath mismatch between scores and trajectories packages",
        )

    scores_trials = scores_root / RESULTS_DIRNAME / TRIALS_DIRNAME
    if scores_trials.is_dir():
        _compare_trials(scores_trials, trials_root, present_ids, statuses, issues)


def validate_trajectory_package(
    trajectories_dir: str | Path,
    *,
    scores_dir: str | Path | None = None,
    release_source: ReleaseSource = "official",
    audit_repo: Path | None = None,
) -> ValidationReport:
    """Validate a trajectories package (optionally against its scores sibling).

    Expected trials come from the official release, as in
    :func:`~nika.workflows.leaderboard.validate.validate_leaderboard_submission`.
    """
    issues = IssueCollector()
    root = resolve_repo_path(trajectories_dir)

    identity = read_package_identity(root, "trajectories", paired_scores=scores_dir)
    if isinstance(identity, ValidationReport):
        return identity
    trials_root = root / TRIALS_DIRNAME

    if not identity.scores_package:
        issues.add(
            "ERROR_IDENTITY_INVALID", f"{IDENTITY_FILENAME} missing scores_package"
        )
    if not identity.trajectories_relpath:
        issues.add(
            "ERROR_IDENTITY_INVALID",
            f"{IDENTITY_FILENAME} missing trajectories_relpath",
        )
    if not identity.run.official:
        issues.add(
            "ERROR_UNOFFICIAL_RUN",
            "run.official must be true for trajectory submissions",
        )

    release, reference, expected_trials = load_reference(
        identity.benchmark.version,
        identity.benchmark.split,
        release_source,
        issues,
    )

    if release and identity.benchmark.scoring_id != release.scoring["id"]:
        issues.add(
            "ERROR_IDENTITY_INVALID", "Trajectory scoring_id does not match the release"
        )
    present_ids, statuses = _read_trajectories(
        root, identity, issues, pinned=bool(release and release.manifest.get("engine"))
    )
    if release is not None and reference is not None:
        coverage_issues(
            release,
            reference,
            submission_trials(expected_trials, present_ids),
            present_ids,
            issues,
            changed_tasks=run_commit_changes(
                release, reference, identity.run.model_dump(), issues
            ),
        )

    if scores_dir is not None:
        scores_root = resolve_repo_path(scores_dir)
        _compare_sibling(
            scores_root, identity, trials_root, present_ids, statuses, issues
        )

    for finding in scan_trajectory_package_dir(root):
        code = (
            "ERROR_TRAJECTORY_INVALID"
            if ": invalid JSONL:" in finding
            else "ERROR_SECRET_FOUND"
        )
        issues.add(code, finding)
    audit = None
    if not issues.has_errors:
        from nika.audit.runner import audit_trajectories, read_package

        audit = audit_trajectories(read_package(root), repo=audit_repo)
        verdict = audit["verdict"]
        summary = (
            f"Trajectory audit: {verdict} ({audit['package']['n_trials']} trials)."
        )
        if verdict in {"block", "warn"}:
            issues.append(
                ValidationIssue(
                    "WARNING_TRAJECTORY_AUDIT",
                    summary=summary,
                )
            )
    return ValidationReport(issues=issues.issues, reference=reference, audit=audit)
