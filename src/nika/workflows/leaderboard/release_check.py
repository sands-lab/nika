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

from nika.workflows.benchmark.official_release import (
    OfficialReleaseUnavailable,
    ReleaseReference,
    ReleaseSource,
    load_reference_release,
    load_release_at,
    release_drift,
    release_tag,
)
from nika.workflows.benchmark.release import (
    BenchmarkRelease,
    ReleaseError,
    pinned_release_tasks,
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


def task_stem(task_id: str) -> str:
    """Readable scenario/problem prefix shared by every version of a task id."""
    return _HASH_SUFFIX_RE.sub("", task_id)[:_STEM_CHARS].rstrip("_-")


@dataclass(frozen=True)
class TrialCoverage:
    drifted_tasks: list[str]
    missing: list[str]
    unexpected: list[str]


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
        if release.manifest.get("engine") is None:
            trials = expand_trials(release.cases, release.n_trials)
        else:
            listed = pinned_release_tasks(release)
            trials = expand_task_trials(listed.tasks, release.n_trials)
            if not release.case_count:
                release = replace(release, case_count=len(listed.tasks))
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
