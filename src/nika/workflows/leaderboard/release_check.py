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

from nika.problems.compat import is_task_release
from nika.workflows.benchmark.official_release import (
    OfficialReleaseUnavailable,
    ReleaseReference,
    ReleaseSource,
    load_reference_release,
    load_release_at,
    patch_comparability_drift,
    release_drift,
    release_tag,
)
from nika.workflows.benchmark.release import (
    BenchmarkRelease,
    ReleaseError,
    is_patch_release,
    pinned_release_tasks,
    revision_base_version,
)
from nika.workflows.benchmark.trials import (
    Trial,
    expand_task_trials,
    expand_trials,
    parse_task_selector,
)
from nika.workflows.leaderboard.issues import IssueCollector, ValidationIssue

_HASH_SUFFIX_RE = re.compile(r"__h[0-9a-f]{12}$")
# ``case_key_for_row`` keeps this many readable characters before the hash.
_STEM_CHARS = 28


def release_trials(release: BenchmarkRelease) -> list[Trial]:
    if release.manifest.get("engine") is not None:
        return expand_task_trials(pinned_release_tasks(release).tasks, release.n_trials)
    return expand_trials(release.cases, release.n_trials)


def task_stem(task_id: str) -> str:
    """Readable scenario/problem prefix shared by every version of a task id."""
    return _HASH_SUFFIX_RE.sub("", task_id)[:_STEM_CHARS].rstrip("_-")


@dataclass(frozen=True)
class TrialCoverage:
    drifted_tasks: list[str]
    missing: list[str]
    unexpected: list[str]


def _trial_field(trial: Trial, field: str):
    return getattr(trial.task, field) if trial.task else trial.row.get(field)


def submission_trials(release, trials, present_ids):
    """Include all required trials and every twin of each submitted vendor.

    Vendor twins are optional per vendor, since each needs licensed images.
    Submitting any twin of a vendor requires every twin the release defines for
    that vendor, so a package cannot choose which twins count.
    """
    if not is_task_release(release.version):
        return trials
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


def result_identity_mismatches(release, expected: list[Trial], results) -> list[str]:
    """Describe submitted results whose task fields disagree with the release.

    Published releases keep their original validation, so they are not checked.
    Results with an unknown ``trial_id`` are left to the coverage check.
    """
    if not is_task_release(release.version):
        return []
    by_id = {trial.trial_id: trial for trial in expected}
    issues = []
    for result in results:
        trial = by_id.get(result.trial_id)
        if trial is None:
            continue
        want = {
            "case_key": trial.case_key,
            "trial_index": trial.trial_index,
            "scenario": trial.task.scenario if trial.task else trial.row["scenario"],
            "problem": ("+".join(trial.task.faults) or "healthy")
            if trial.task
            else str(trial.row["problem"]),
        }
        for field, value in want.items():
            if getattr(result, field) != value:
                issues.append(
                    f"{result.trial_id}: {field} {getattr(result, field)!r} "
                    f"!= release {value!r}"
                )
    return issues


def aggregation_rows(release, trials):
    if not is_task_release(release.version):
        return None
    rows = []
    for trial in trials:
        if trial.trial_index != 1:
            continue
        if trial.task is None:
            rows.append(trial.row)
        else:
            task = trial.task
            rows.append(
                {
                    **task.model_dump(exclude_none=True),
                    "problem": "+".join(task.faults) or "healthy",
                }
            )
    return rows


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


def patch_comparability_issues(
    release: BenchmarkRelease,
    reference: ReleaseReference,
    issues: IssueCollector,
) -> None:
    """Verify a patch release matches its benchmark revision's base release.

    Engine commit differences across patches are expected and ignored; task,
    ground-truth, split, or scoring differences fail comparability checks.
    """
    if not is_patch_release(release.version):
        return
    base_version = revision_base_version(release.version)
    try:
        base_release, base_ref = load_reference_release(
            base_version, split=release.split, source=reference.source
        )
    except ReleaseError as exc:
        issues.append(
            ValidationIssue(
                "ERROR_RELEASE_UNAVAILABLE",
                summary=(
                    f"revision {release.revision} base release {base_version} "
                    f"({release.split}) could not be read to verify patch {release.version}"
                ),
                details=[str(exc)],
            )
        )
        return
    drift = patch_comparability_drift(base_release, release)
    if drift.drifted:
        items = [
            *drift.changed_settings,
            *drift.changed_tasks,
            *drift.added_tasks,
        ]
        issues.append(
            ValidationIssue(
                "ERROR_BENCHMARK_MISMATCH",
                summary=(
                    f"patch release {release.version} differs from revision "
                    f"{release.revision} base {base_version}"
                ),
                items=items,
                details=[
                    f"Base release: {base_ref.describe()}",
                    f"Patch release: {reference.describe()}",
                ],
            )
        )


def run_commit_changes(
    release: BenchmarkRelease,
    reference: ReleaseReference,
    commit: str | None,
    issues: IssueCollector,
) -> list[str]:
    """Check release settings and return task ids changed at the run's commit.

    This catches changes that keep a task id, such as edited ground truth.
    """
    if reference.source != "official" or not commit or commit == reference.commit:
        return []
    try:
        at_commit = load_release_at(
            reference.version, commit, split=release.split, repo=reference.repo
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
