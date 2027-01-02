"""Local validation for leaderboard submission packages."""

from __future__ import annotations

from pathlib import Path

from nika.evaluator.validity import (
    EMPTY_TRACE,
    FAULT_ABSENT_AT_CLEANUP,
    validity_findings,
)
from nika.release.catalog import BenchmarkRelease
from nika.release.official import ReleaseSource
from nika.workflows.benchmark.trials import Trial
from nika.workflows.leaderboard.aggregate import (
    build_rca_confusion,
    metrics_nearly_equal,
)
from nika.workflows.leaderboard.contact import contact_error
from nika.workflows.leaderboard.issues import (
    IssueCollector,
    LeaderboardValidateError,
    ValidationReport,
)
from nika.workflows.leaderboard.package_reader import (
    failed,
    load_json,
    read_package_identity,
)
from nika.workflows.leaderboard.release_check import (
    aggregate_release_trials,
    coverage_issues,
    load_reference,
    result_identity_mismatches,
    run_commit_changes,
    submission_trials,
)
from nika.workflows.leaderboard.schema import (
    METRICS_FILENAME,
    RCA_CONFUSION_FILENAME,
    RESULTS_DIRNAME,
    TRIAL_RESULT_FILENAME,
    TRIALS_DIRNAME,
    AggregatedMetrics,
    PackageIdentity,
    RcaConfusion,
    TrialResult,
    resolve_repo_path,
)
from nika.workflows.leaderboard.secrets import scan_package_dir

__all__ = [
    "LeaderboardValidateError",
    "ValidationReport",
    "validate_leaderboard_submission",
]


def benchmark_identity_mismatches(
    identity: PackageIdentity, release: BenchmarkRelease
) -> list[str]:
    """Describe benchmark identity fields that differ from the release."""
    checks = [
        ("id", identity.benchmark.id, release.id),
        ("version", identity.benchmark.version, release.version),
        ("split", identity.benchmark.split, release.split),
        ("case_count", identity.benchmark.case_count, release.case_count),
        ("n_trials", identity.benchmark.n_trials, release.n_trials),
        (
            "leaderboard_primary",
            identity.benchmark.leaderboard_primary,
            release.primary_metric,
        ),
        ("scoring_id", identity.benchmark.scoring_id, release.scoring["id"]),
    ]
    return [
        f"benchmark.{label} mismatch: submission has {left!r}, release has {right!r}"
        for label, left, right in checks
        if left != right
    ]


def _summary_file[T: (AggregatedMetrics, RcaConfusion)](
    results: Path, name: str, schema: type[T], issues: IssueCollector
) -> T | None:
    try:
        return schema.model_validate(load_json(results / name))
    except (OSError, ValueError, RecursionError) as exc:
        issues.add("ERROR_RESULTS_INVALID", f"invalid {RESULTS_DIRNAME}/{name}: {exc}")
        return None


def _read_results(
    root: Path, issues: IssueCollector
) -> tuple[list[TrialResult], set[str]]:
    trials_root = root / RESULTS_DIRNAME / TRIALS_DIRNAME
    trial_results: list[TrialResult] = []
    seen_ids: set[str] = set()
    for trial_dir_path in sorted(p for p in trials_root.iterdir() if p.is_dir()):
        result_path = trial_dir_path / TRIAL_RESULT_FILENAME
        if not result_path.is_file():
            issues.add(
                "ERROR_PACKAGE_INCOMPLETE",
                f"missing {result_path.relative_to(root).as_posix()}",
            )
            continue
        try:
            trial = TrialResult.model_validate(load_json(result_path), by_name=False)
        except (OSError, ValueError, RecursionError) as exc:
            issues.add(
                "ERROR_RESULTS_INVALID",
                f"invalid trial result {trial_dir_path.name}: {exc}",
            )
            continue
        if trial.trial_id != trial_dir_path.name:
            issues.add(
                "ERROR_RESULTS_INVALID",
                f"trial directory name {trial_dir_path.name!r} != "
                f"result.trial_id {trial.trial_id!r}",
            )
        if trial.trial_id in seen_ids:
            issues.add("ERROR_RESULTS_INVALID", f"duplicate trial_id: {trial.trial_id}")
        seen_ids.add(trial.trial_id)
        trial_results.append(trial)

    return trial_results, seen_ids


def _validate_scores(
    issues: IssueCollector,
    trial_results: list[TrialResult],
    metrics: AggregatedMetrics,
    recomputed: AggregatedMetrics,
    max_harness_rate: float,
) -> None:
    issues.extend("ERROR_SCORE_MISMATCH", metrics_nearly_equal(recomputed, metrics))
    status_counts = recomputed.status_counts or {}
    n_grading = int(status_counts.get("grading_error") or 0)
    n_infra = int(status_counts.get("infra_error") or 0)
    if n_grading:
        issues.add(
            "ERROR_GRADING_ERROR",
            f"grading_error trials forbidden in submission (found {n_grading})",
        )
    issues.extend(
        "ERROR_EMPTY_TRACE",
        [t.trial_id for t in trial_results if EMPTY_TRACE in t.validity_flags],
    )
    issues.extend(
        "WARNING_FAULT_ABSENT",
        [
            f"{t.trial_id}: {FAULT_ABSENT_AT_CLEANUP}"
            for t in trial_results
            if FAULT_ABSENT_AT_CLEANUP in t.validity_flags
        ],
    )
    v_errors, v_warnings = validity_findings(
        {
            flag: count
            for flag, count in recomputed.validity_counts.items()
            if flag not in (EMPTY_TRACE, FAULT_ABSENT_AT_CLEANUP)
        },
        len(trial_results),
        max_harness_rate=max_harness_rate,
    )
    issues.extend("ERROR_RUN_VALIDITY", v_errors)
    issues.extend("WARNING_RUN_VALIDITY", v_warnings)
    if n_infra:
        issues.add(
            "ERROR_INFRA_ERROR",
            f"residual infra_error trials forbidden in submission "
            f"(found {n_infra}; re-run until none remain)",
        )


def _audit_scores(
    audit: dict,
    recomputed: AggregatedMetrics,
    release: BenchmarkRelease,
    expected: list[Trial],
    trial_results: list[TrialResult],
) -> None:
    # Preserve release-specific task weights, objectives and slice exclusions.
    primary = recomputed.primary_metric
    flagged = audit["flagged_trials"]
    audited = recomputed
    if flagged:
        audited = aggregate_release_trials(
            release,
            expected,
            [
                t.model_copy(update={"metrics": {**t.metrics, primary: 0.0}})
                if t.trial_id in flagged
                else t
                for t in trial_results
            ],
        )
    for name, result in (("submitted", recomputed), ("audited", audited)):
        audit["scores"][f"{primary}_{name}"] = (
            result.main_score if result.main_score is not None else result.mean_rca_f1
        )


def validate_leaderboard_submission(
    submission_dir: str | Path,
    *,
    max_harness_rate: float | None = None,
    release_source: ReleaseSource = "official",
    trajectories_dir: str | Path | None = None,
    audit_repo: Path | None = None,
) -> ValidationReport:
    """Validate a leaderboard submission package. Returns a report (does not raise).

    Expected trials come from the official tag or published release commit.
    ``release_source="local"`` reads this checkout for offline development.
    Empty traces and absent faults reject submission at any rate. Harness
    flags reject submission above ``max_harness_rate``, which defaults to the
    release's ``evaluation.validity.max_harness_rate``; other flags warn.
    """
    issues = IssueCollector()
    root = resolve_repo_path(submission_dir)

    identity = read_package_identity(root, "submission")
    if isinstance(identity, ValidationReport):
        return identity

    results_root = root / RESULTS_DIRNAME
    if failure := contact_error(root):
        return failed("ERROR_METADATA_INVALID", failure)

    metrics = _summary_file(results_root, METRICS_FILENAME, AggregatedMetrics, issues)
    confusion = _summary_file(
        results_root, RCA_CONFUSION_FILENAME, RcaConfusion, issues
    )
    recomputed = None
    trial_results, seen_ids = _read_results(root, issues)
    release, reference, expected_trials = load_reference(
        identity.benchmark.version,
        identity.benchmark.split,
        release_source,
        issues,
    )

    if release is not None and reference is not None:
        issues.extend(
            "ERROR_BENCHMARK_MISMATCH", benchmark_identity_mismatches(identity, release)
        )

        expected_trials = submission_trials(expected_trials, seen_ids)
        coverage = coverage_issues(
            release,
            reference,
            expected_trials,
            seen_ids,
            issues,
            changed_tasks=run_commit_changes(
                release, reference, identity.run.model_dump(), issues
            ),
        )
        identity_mismatches = result_identity_mismatches(expected_trials, trial_results)
        issues.extend("ERROR_RESULTS_INVALID", identity_mismatches)
        complete = not (
            coverage.drifted_tasks
            or coverage.missing
            or coverage.unexpected
            or identity_mismatches
        )

        if metrics is not None and complete:
            try:
                recomputed = aggregate_release_trials(
                    release, expected_trials, trial_results
                )
            except ValueError as exc:
                return failed("ERROR_RESULTS_INVALID", str(exc))
            _validate_scores(
                issues,
                trial_results,
                metrics,
                recomputed,
                release.max_harness_rate
                if max_harness_rate is None
                else max_harness_rate,
            )

        if confusion is not None and complete:
            recomputed_confusion = build_rca_confusion(trial_results)
            if recomputed_confusion.model_dump(mode="json") != confusion.model_dump(
                mode="json"
            ):
                issues.add(
                    "ERROR_SCORE_MISMATCH",
                    f"{RESULTS_DIRNAME}/{RCA_CONFUSION_FILENAME} does not match "
                    "trial RCA labels",
                )

    if not identity.run.official:
        issues.add(
            "ERROR_UNOFFICIAL_RUN",
            "run.official must be true for leaderboard submissions",
        )

    issues.extend("ERROR_SECRET_FOUND", scan_package_dir(root))

    from nika.workflows.leaderboard.validate_trajectories import (
        sibling_trajectories_dir,
        validate_trajectory_package,
    )

    audit = None
    trajectories = (
        Path(trajectories_dir)
        if trajectories_dir is not None
        else sibling_trajectories_dir(root)
    )
    if trajectories_dir is not None or trajectories.is_dir():
        paired = validate_trajectory_package(
            trajectories,
            scores_dir=root,
            audit_repo=audit_repo,
            release_source=release_source,
        )
        for issue in paired.issues:
            issues.append(issue)
        audit = paired.audit
        if (
            audit is not None
            and recomputed is not None
            and release is not None
            and not issues.has_errors
        ):
            _audit_scores(audit, recomputed, release, expected_trials, trial_results)
    else:
        issues.add(
            "WARNING_TRAJECTORY_AUDIT_NOT_RUN",
            "Provide --trajectories or the paired sibling directory.",
        )
    return ValidationReport(issues=issues.issues, reference=reference, audit=audit)
