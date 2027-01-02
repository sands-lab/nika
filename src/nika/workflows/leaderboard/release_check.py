"""Check a package or result directory against the official release.

A trial id embeds a hash of its task definition, so a run made from another copy
of the release shows the same task stem with a different hash. Those tasks are
reported once as ``ERROR_RELEASE_DRIFT`` instead of as missing and unexpected
trials.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, replace

from nika.incident import HEALTHY_FAILURE, join_failure_label
from nika.release.catalog import (
    BenchmarkRelease,
    ReleaseError,
)
from nika.release.official import (
    OFFICIAL_REPO,
    PUBLISHED_COMMITS,
    OfficialReleaseUnavailable,
    ReleaseReference,
    ReleaseSource,
    approved_engine_commits,
    load_reference_release,
    load_release_at,
    release_drift,
    release_tag,
)
from nika.release.provenance import pinned_run_engine
from nika.task_identity import parse_task_selector
from nika.workflows.benchmark.run_settings import pinned_release_tasks
from nika.workflows.benchmark.trials import Trial, expand_task_trials, expand_trials
from nika.workflows.leaderboard.aggregate import aggregate_trial_results
from nika.workflows.leaderboard.issues import IssueCollector, ValidationIssue
from nika.workflows.leaderboard.schema import AggregatedMetrics, TrialResult

_HASH_SUFFIX_RE = re.compile(r"__h[0-9a-f]{12}$")
# ``task_id_for_row`` keeps this many readable characters before the hash.
_STEM_CHARS = 28


def release_trials(release: BenchmarkRelease) -> list[Trial]:
    if release.manifest.get("engine") is not None:
        return expand_task_trials(pinned_release_tasks(release).tasks, release.n_trials)
    return expand_trials(release.cases, release.n_trials)


def task_stem(task_id: str) -> str:
    """Readable scenario/failure prefix shared by every version of a task id."""
    return _HASH_SUFFIX_RE.sub("", task_id)[:_STEM_CHARS].rstrip("_-")


@dataclass(frozen=True)
class TrialCoverage:
    drifted_tasks: list[str]
    missing: list[str]
    unexpected: list[str]


def _trial_field(trial: Trial, field: str):
    return getattr(trial.task, field) if trial.task else (trial.row or {}).get(field)


def submission_trials(trials, present_ids):
    """Include all required trials and every twin of each submitted vendor.

    Vendor twins are optional per vendor, since each needs licensed images.
    Submitting any twin of a vendor requires every twin the release defines for
    that vendor, so a package cannot choose which twins count.
    """
    submitted = {parse_task_selector(value)[0] for value in present_ids}
    vendors = {
        _trial_field(trial, "router_platform")
        for trial in trials
        if _trial_field(trial, "slice") == "vendor_twin" and trial.case_key in submitted
    }
    return [
        trial
        for trial in trials
        if _trial_field(trial, "slice") != "vendor_twin"
        or _trial_field(trial, "router_platform") in vendors
    ]


def trial_row(trial: Trial) -> dict:
    """Project engine metadata and local trials onto the same catalog fields."""
    if trial.task is None:
        assert trial.row is not None
        return trial.row
    return {
        **trial.task.model_dump(exclude_none=True, exclude={"faults"}),
        "failures": trial.task.faults,
        "failure": join_failure_label(trial.task.faults) or HEALTHY_FAILURE,
    }


def result_identity_mismatches(expected: list[Trial], results) -> list[str]:
    """Describe submitted results whose task fields disagree with the release.

    Results with an unknown ``trial_id`` are left to the coverage check.
    """
    by_id = {trial.trial_id: trial for trial in expected}
    issues = []
    for result in results:
        trial = by_id.get(result.trial_id)
        if trial is None:
            continue
        row = trial_row(trial)
        want = {
            "case_key": trial.case_key,
            "trial_index": trial.trial_index,
            "scenario": row["scenario"],
            "problem": str(row["failure"]),
        }
        actual = result.model_dump(by_alias=True)
        for field, value in want.items():
            if actual[field] != value:
                issues.append(
                    f"{result.trial_id}: {field} {actual[field]!r} != release {value!r}"
                )
    return issues


def aggregation_rows(scoring: dict, trials: list[Trial]) -> list[dict] | None:
    if scoring.get("aggregation", "trial") == "trial":
        return None
    return [trial_row(trial) for trial in trials if trial.trial_index == 1]


def aggregate_release_trials(
    release: BenchmarkRelease, expected: list[Trial], results: list[TrialResult]
) -> AggregatedMetrics:
    """Use identical task weights, objectives and slices for packing and both score checks."""
    return aggregate_trial_results(
        results,
        n_trials_expected=len(expected),
        primary_metric=release.primary_metric,
        task_rows=aggregation_rows(release.scoring, expected),
        trials_per_task=release.n_trials,
    )


def compare_trial_ids(
    expected: list[Trial],
    present_ids: set[str],
    *,
    changed_tasks: list[str] | None = None,
) -> TrialCoverage:
    """Split trial-id differences into drifted tasks, missing, and unexpected trials.

    A task counts as drifted when none of its trials are present and the package
    has unexpected trials with the same task stem, or when ``changed_tasks``
    (from comparing task definitions directly) lists it.
    """
    expected_ids = {trial.trial_id for trial in expected}
    expected_tasks = {trial.case_key for trial in expected}
    present_tasks = {parse_task_selector(tid)[0] for tid in present_ids}
    unexpected_ids = present_ids - expected_ids

    unexpected_by_stem: dict[str, set[str]] = defaultdict(set)
    for trial_id in unexpected_ids:
        task_id = parse_task_selector(trial_id)[0]
        if task_id not in expected_tasks:
            unexpected_by_stem[task_stem(task_id)].add(trial_id)

    drifted = set(changed_tasks or ()) & expected_tasks
    explained: set[str] = set()
    for task_id in expected_tasks - present_tasks:
        stem = task_stem(task_id)
        if unexpected_by_stem.get(stem):
            drifted.add(task_id)
            explained |= unexpected_by_stem[stem]

    missing = sorted(
        trial.trial_id
        for trial in expected
        if trial.trial_id not in present_ids and trial.case_key not in drifted
    )
    return TrialCoverage(
        drifted_tasks=sorted(drifted),
        missing=missing,
        unexpected=sorted(unexpected_ids - explained),
    )


def load_reference(
    version: str,
    split: str,
    source: ReleaseSource,
    issues: IssueCollector,
) -> tuple[BenchmarkRelease | None, ReleaseReference | None, list[Trial]]:
    """Load the release to check against, recording why it failed if it did."""
    try:
        release, reference = load_reference_release(version, split=split, source=source)
        trials = release_trials(release)
        if not release.case_count:
            release = replace(release, case_count=len(trials) // release.n_trials)
    except ReleaseError as exc:
        issues.append(
            ValidationIssue(
                "ERROR_RELEASE_UNAVAILABLE",
                summary=f"release {version} ({split}) could not be read",
                details=[str(exc)],
            )
        )
        return None, None, []
    if reference.source == "local":
        issues.add("WARNING_LOCAL_RELEASE")
    return release, reference, trials


def check_trial_engine(
    record: dict, run: dict, trial_id: str, issues: IssueCollector
) -> None:
    """Trial evidence, when present, must agree with the verified run."""
    if "engine" not in record:
        return
    engine = record["engine"]
    provenance = run.get("provenance")
    current = provenance.get("engine") if isinstance(provenance, dict) else None
    expected = (
        current.get("commit")
        if isinstance(current, dict)
        else run.get("nika_git_commit")
    )
    if (
        not isinstance(engine, dict)
        or not expected
        or engine.get("engine_commit", engine.get("commit")) != expected
    ):
        issues.add(
            "ERROR_BENCHMARK_MISMATCH",
            f"{trial_id}: engine commit differs from the run",
        )


def _check_pinned_run(
    release: BenchmarkRelease,
    reference: ReleaseReference,
    run: dict,
    issues: IssueCollector,
) -> None:
    """Only pre-provenance 0.1/0.2 runs at a published commit may use frontend evidence."""
    approved = approved_engine_commits(release, reference)
    if run.get("provenance") is None and not run.get("provenance_history"):
        if (
            release.version in PUBLISHED_COMMITS
            and run.get("nika_git_commit") in approved
        ):
            issues.add(
                "WARNING_RUN_COMMIT_UNVERIFIED",
                "Legacy run has no separate engine provenance",
            )
            return
        issues.add(
            "ERROR_BENCHMARK_MISMATCH", "Missing approved engine commit provenance"
        )
        return
    try:
        pinned_run_engine(run)
    except ValueError as exc:
        issues.add("ERROR_BENCHMARK_MISMATCH", str(exc))
        return
    commit = run["provenance"]["engine"].get("commit")
    for snapshot in [*run.get("provenance_history", []), run["provenance"]]:
        engine = snapshot["engine"]
        if (
            commit not in approved
            or engine.get("commit") != commit
            or engine.get("dirty")
            or engine.get("release") not in (None, release.version)
        ):
            issues.add(
                "ERROR_BENCHMARK_MISMATCH",
                f"Unapproved or inconsistent engine commit for {release.ref}: {engine.get('commit')!r}",
            )
            return


def run_commit_changes(
    release: BenchmarkRelease,
    reference: ReleaseReference,
    run: dict,
    issues: IssueCollector,
) -> list[str]:
    """Check release settings and return task ids changed at the run's commit.

    This catches changes that keep a task id, such as edited ground truth.
    """
    if release.manifest.get("engine") and (
        reference.source == "official" or release.version in PUBLISHED_COMMITS
    ):
        _check_pinned_run(release, reference, run, issues)
        return []
    commit = run.get("nika_git_commit")
    if reference.source != "official" or not commit or commit == reference.commit:
        return []
    try:
        at_commit = load_release_at(
            reference.version,
            commit,
            split=release.split,
            repo=reference.repo or OFFICIAL_REPO,
        )
    except (OfficialReleaseUnavailable, ReleaseError) as exc:
        issues.append(
            ValidationIssue("WARNING_RUN_COMMIT_UNVERIFIED", details=[str(exc)])
        )
        return []
    drift = release_drift(release, at_commit)
    if drift.changed_settings:
        issues.append(
            ValidationIssue(
                "ERROR_BENCHMARK_MISMATCH",
                summary="release settings at the run's NIKA commit differ from the official release",
                items=drift.changed_settings,
                details=[f"Checked against: {reference.describe()}"],
                fix=_rerun_fix(release, reference),
            )
        )
    return drift.changed_tasks


def coverage_issues(
    release: BenchmarkRelease,
    reference: ReleaseReference,
    expected: list[Trial],
    present_ids: set[str],
    issues: IssueCollector,
    *,
    changed_tasks: list[str] | None = None,
) -> TrialCoverage:
    """Record drift, missing, and unexpected trials; return the classification."""
    coverage = compare_trial_ids(expected, present_ids, changed_tasks=changed_tasks)
    if coverage.drifted_tasks:
        issues.append(release_drift_issue(release, reference, coverage.drifted_tasks))
    issues.extend("ERROR_TRIALS_MISSING", coverage.missing)
    issues.extend("ERROR_TRIALS_UNEXPECTED", coverage.unexpected)
    return coverage


def _rerun_fix(release: BenchmarkRelease, reference: ReleaseReference) -> str:
    version = reference.version
    target = reference.commit or reference.tag or release_tag(version)
    return (
        f"Fetch the reported reference (`git fetch origin {target}`) and create "
        f"a separate checkout (`git worktree add <release-checkout> {target}`). "
        "Install that checkout's dependencies and restore the original agent "
        "implementation and model, provider, serving, and harness settings. "
        "Pass the original settings in a compatible run config at an absolute path. "
        "Rerun the release into a new result "
        f"directory with `nika benchmark run --release {version} --split {release.split} "
        "--run-config <original-run-config> --result_dir <new-results>`, "
        "and pack that run. Keep the original results."
    )


def release_drift_issue(
    release: BenchmarkRelease,
    reference: ReleaseReference,
    changed_tasks: list[str],
) -> ValidationIssue:
    version = reference.version
    label = "official release" if reference.source == "official" else "release"
    return ValidationIssue(
        "ERROR_RELEASE_DRIFT",
        items=list(changed_tasks),
        summary=(
            f"task definitions differ from {label} {version} "
            f"({len(changed_tasks)} tasks)"
        ),
        details=[f"Checked against: {reference.describe()}"],
        fix=_rerun_fix(release, reference),
    )
