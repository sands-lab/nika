"""Aggregate per-trial leaderboard metrics."""

from __future__ import annotations

from collections import Counter, defaultdict
from functools import cache
from math import isfinite, sqrt
from statistics import mean
from typing import Any, TypedDict

from nika.evaluator.score_status import SCORE_STATUSES
from nika.evaluator.validity import count_validity_flags
from nika.incident import HEALTHY_FAILURE
from nika.release.network_identity import MAIN_SLICES
from nika.task_identity import task_id_for_row
from nika.workflows.leaderboard.schema import (
    PRIMARY_METRIC,
    AggregatedMetrics,
    RcaConfusion,
    RcaConfusionPair,
    TrialResult,
)

_FLOAT_TOL = 1e-9


# Only these metrics belong to a particular NIKA diagnosis objective.
_OBJECTIVES = {
    "detection_score": "detection",
    "localization_f1": "localization",
    "rca_f1": "rca",
}


def trial_metric(trial: TrialResult, metric: str) -> float:
    """Keep engine-defined units and signs. Unscored trials contribute zero."""
    value = trial.metrics.get(metric)
    if trial.score_status != "scored" or value is None:
        return 0.0
    return float(value)


def _is_healthy_trial(trial: TrialResult) -> bool:
    return trial.failure == HEALTHY_FAILURE or not str(trial.failure or "").strip()


class _TrialTotals(TypedDict):
    primary_metric: str
    n_trials_expected: int
    n_trials_present: int
    n_success: int
    n_agent_failed: int
    status_counts: dict[str, int]
    submission_rate: float
    token_totals: dict[str, int]
    steps_totals: dict[str, int]
    validity_counts: dict[str, int]


def _require_primary(trials: list[TrialResult], metric: str) -> None:
    for trial in trials:
        value = trial.metrics.get(metric)
        if trial.score_status == "scored" and (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not isfinite(value)
        ):
            raise ValueError(
                f"Trial {trial.trial_id} lacks primary metric {metric!r} (expected a finite number)"
            )


def aggregate_trial_results(
    trials: list[TrialResult],
    *,
    n_trials_expected: int,
    primary_metric: str = PRIMARY_METRIC,
    task_rows: list[dict[str, Any]] | None = None,
    trials_per_task: int | None = None,
) -> AggregatedMetrics:
    status_counts: dict[str, int] = {status: 0 for status in SCORE_STATUSES}
    for trial in trials:
        status_counts[trial.score_status] += 1

    def totals(*keys: str) -> dict[str, int]:
        return {key: sum(int(t.metrics.get(key) or 0) for t in trials) for key in keys}

    denom = max(n_trials_expected, 1)
    common = _TrialTotals(
        primary_metric=primary_metric,
        n_trials_expected=n_trials_expected,
        n_trials_present=len(trials),
        n_success=sum(t.outcome == "success" for t in trials),
        n_agent_failed=sum(t.outcome == "agent_failed" for t in trials),
        status_counts=status_counts,
        submission_rate=status_counts["scored"] / denom,
        token_totals=totals("in_tokens", "out_tokens"),
        steps_totals=totals("steps", "tool_calls", "tool_errors"),
        validity_counts=count_validity_flags(t.validity_flags for t in trials),
    )
    if task_rows is not None:
        return _aggregate_release_tasks(common, trials, task_rows, trials_per_task)

    _require_primary(trials, primary_metric)
    case_solved: dict[str, bool] = {}
    for trial in trials:
        solved = trial.score_status == "scored" and trial.metrics.get("rca_f1") == 1
        case_solved[trial.case_key] = case_solved.get(trial.case_key, True) and solved

    scored = [t for t in trials if t.score_status == "scored"]
    faults = [t for t in trials if not _is_healthy_trial(t)]
    healthy = [t for t in trials if _is_healthy_trial(t)]

    def average(group, metric, denominator=None):
        return sum(trial_metric(t, metric) for t in group) / (
            denominator or len(group) or 1
        )

    return AggregatedMetrics(
        **common,
        mean_rca_f1=average(trials, "rca_f1", denom),
        mean_localization_f1=average(trials, "localization_f1", denom),
        mean_detection_score=average(trials, "detection_score", denom),
        main_score=average(trials, primary_metric, denom)
        if primary_metric != PRIMARY_METRIC
        else None,
        case_consistency=sum(case_solved.values()) / (len(case_solved) or 1),
        conditional_mean_rca_f1=average(scored, "rca_f1") if scored else None,
        conditional_mean_localization_f1=average(scored, "localization_f1")
        if scored
        else None,
        conditional_mean_detection_score=average(scored, "detection_score")
        if scored
        else None,
        fault_mean_rca_f1=average(faults, "rca_f1"),
        fault_mean_localization_f1=average(faults, "localization_f1"),
        healthy_mean_detection_score=average(healthy, "detection_score"),
    )


def _release_groups(task_rows: list[dict], trials: list[TrialResult]):
    metadata = {}
    for row in task_rows:
        key = row.get("task_id") or task_id_for_row(row)
        metadata[key] = {
            "slice": "healthy" if row["failure"] == HEALTHY_FAILURE else "core",
            "objectives": _OBJECTIVES.values(),
            **row,
        }
    groups = {key: [] for key in metadata}
    for trial in trials:
        if trial.case_key not in metadata:
            raise ValueError(
                f"Trial references an unknown release task: {trial.case_key}"
            )
        # The release's fault label stays authoritative over the submitted one.
        groups[trial.case_key].append(trial)

    return metadata, groups


def _conditional_scores(result: AggregatedMetrics, main, metadata, groups) -> None:
    for metric, objective in _OBJECTIVES.items():
        values = []
        for key in main:
            if objective not in metadata[key]["objectives"]:
                continue
            scored = [t for t in groups[key] if t.score_status == "scored"]
            if scored:
                values.append(mean(trial_metric(t, metric) for t in scored))
        setattr(result, f"conditional_mean_{metric}", mean(values) if values else None)


def _healthy_false_positive_rate(healthy, groups) -> float | None:
    # FPR is defined on submitted healthy diagnoses; submission coverage is
    # reported separately. Missing submissions still receive zero main credit.
    rates = []
    for key in healthy:
        scored = [
            t
            for t in groups[key]
            if t.score_status == "scored"
            and t.metrics.get("detection_score") is not None
        ]
        if scored:
            rates.append(mean(1 - float(t.metrics["detection_score"]) for t in scored))
    return mean(rates) if rates else None


def _vendor_deltas(result: AggregatedMetrics, metadata, groups, task_mean) -> None:
    comparisons = defaultdict(list)
    unmatched = Counter()
    for key, m in sorted(metadata.items()):
        if m.get("slice") != "vendor_twin":
            continue
        vendor = m["router_platform"]
        tier = m.get("vendor_tier")
        if tier not in {"A", "C"}:
            raise ValueError("Vendor twins require vendor_tier: A or C")
        targets = [(tier, vendor)]
        if tier == "A":
            targets.append((tier, "all_vendors"))
        base = m.get("base_task_id")
        if (
            base in metadata
            and metadata[base].get("slice") == "core"
            and groups[key]
            and groups[base]
        ):
            twin_value = task_mean(key, result.primary_metric)
            base_value = task_mean(base, result.primary_metric)
            if twin_value is not None and base_value is not None:
                for target in targets:
                    comparisons[target].append((m["failure"], twin_value - base_value))
                continue
        unmatched.update(targets)
    for tier, vendor in sorted(comparisons.keys() | unmatched.keys()):
        pairs = comparisons[tier, vendor]
        delta = mean(d for _, d in pairs) if pairs else None
        clusters = defaultdict(float)
        if delta is not None:
            for fault, d in pairs:
                clusters[fault] += d - delta
        g, n = len(clusters), len(pairs)
        interval = None
        if g > 1 and delta is not None:
            se = sqrt(g / (g - 1) * sum(v * v for v in clusters.values())) / n
            from scipy.stats import t as student_t

            radius = float(student_t.ppf(0.975, g - 1)) * se
            interval = [delta - radius, delta + radius]
        result.vendor_deltas.setdefault(tier, {})[vendor] = {
            "delta": delta,
            "ci95": interval,
            "n_pairs": n,
            "n_fault_clusters": g,
            "n_unmatched": unmatched[tier, vendor],
            "ci_method": "fault-clustered t interval",
        }


def _aggregate_release_tasks(
    common: _TrialTotals,
    trials: list[TrialResult],
    task_rows: list[dict],
    trials_per_task: int | None,
) -> AggregatedMetrics:
    """Average trials within tasks before averaging tasks and matched deltas."""
    metadata, groups = _release_groups(task_rows, trials)

    primary = common["primary_metric"]
    objective = _OBJECTIVES.get(primary)
    for key, group in groups.items():
        if objective is None or objective in metadata[key]["objectives"]:
            _require_primary(group, primary)

    @cache
    def task_mean(key, metric):
        objective = _OBJECTIVES.get(metric)
        if objective is not None and objective not in metadata[key]["objectives"]:
            return None
        asked = groups[key]
        denominator = max(len(asked), trials_per_task or 0)
        if not denominator:
            return None
        return sum(trial_metric(t, metric) for t in asked) / denominator

    def average(keys, metric):
        values = [v for key in keys if (v := task_mean(key, metric)) is not None]
        return mean(values) if values else None

    main = [k for k, m in metadata.items() if m["slice"] in MAIN_SLICES]
    complete = sum(
        bool(groups[key])
        and (trials_per_task is None or len(groups[key]) == trials_per_task)
        and all(
            t.score_status == "scored" and t.metrics.get("rca_f1") == 1
            for t in groups[key]
        )
        for key in main
    )
    result = AggregatedMetrics(
        **common,
        main_score=average(main, common["primary_metric"]),
        mean_rca_f1=average(main, "rca_f1") or 0.0,
        mean_localization_f1=average(main, "localization_f1") or 0.0,
        mean_detection_score=average(main, "detection_score") or 0.0,
        case_consistency=complete / (len(main) or 1),
    )
    _conditional_scores(result, main, metadata, groups)
    healthy = [k for k in main if metadata[k].get("slice") == "healthy"]
    result.healthy_false_positive_rate = _healthy_false_positive_rate(healthy, groups)
    result.healthy_mean_detection_score = average(healthy, "detection_score") or 0.0
    faults = [k for k in main if metadata[k].get("slice", "core") != "healthy"]
    result.fault_mean_rca_f1 = average(faults, "rca_f1") or 0.0
    result.fault_mean_localization_f1 = average(faults, "localization_f1") or 0.0

    _vendor_deltas(result, metadata, groups, task_mean)
    return result


def _nearly_equal(left: Any, right: Any) -> bool:
    """Structural equality that compares floats within ``_FLOAT_TOL``.

    ``vendor_deltas`` intervals come from scipy, whose ``t.ppf`` may differ in
    the last bits between versions.
    """
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _nearly_equal(left[k], right[k]) for k in left
        )
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            _nearly_equal(x, y) for x, y in zip(left, right, strict=True)
        )
    if isinstance(left, float) or isinstance(right, float):
        if isinstance(left, bool) or isinstance(right, bool):
            return left == right
        if not isinstance(left, (int, float)) or not isinstance(right, (int, float)):
            return False
        return isfinite(left) and isfinite(right) and abs(left - right) <= _FLOAT_TOL
    return left == right


def metrics_nearly_equal(a: AggregatedMetrics, b: AggregatedMetrics) -> list[str]:
    """Return mismatch descriptions if aggregates disagree."""
    issues: list[str] = []
    for field in AggregatedMetrics.model_fields:
        expected, actual = getattr(a, field), getattr(b, field)
        if not _nearly_equal(expected, actual):
            issues.append(f"metrics.{field}: expected {expected!r}, got {actual!r}")
    return issues


def build_rca_confusion(trials: list[TrialResult]) -> RcaConfusion:
    """Build multi-label GT→predicted edge counts for RCA confusion display."""
    pair_counts: Counter[tuple[str, str]] = Counter()
    missing_ids: list[str] = []
    for trial in trials:
        if trial.predicted_fault_types is None:
            missing_ids.append(trial.trial_id)
            continue
        for gt in trial.gt_fault_types:
            for pred in trial.predicted_fault_types:
                pair_counts[(gt, pred)] += 1
    pairs = [
        RcaConfusionPair(gt=gt, predicted=pred, count=count)
        for (gt, pred), count in sorted(
            pair_counts.items(), key=lambda item: (-item[1], item[0][0], item[0][1])
        )
    ]
    return RcaConfusion(
        pairs=pairs,
        n_missing_prediction=len(missing_ids),
        missing_prediction_trial_ids=sorted(missing_ids),
    )
