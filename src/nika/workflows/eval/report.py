"""Aggregate finished session artifacts into a renderer-agnostic summary report.

Scoring reuses ``nika.workflows.leaderboard.aggregate`` so this report and a
leaderboard submission built from the same result directory cannot disagree.

* Non-``scored`` trials contribute ``0.0`` to the primary mean.
* Healthy (no-fault) cases have no root cause, so RCA/localization are
  meaningless for them and only ``detection_score`` is reported.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from nika.engine_protocol import RESERVED_METRIC_KEYS, TaskList
from nika.evaluation.result_log import (
    GROUND_TRUTH_FILENAME,
    LLM_JUDGE_FILENAME,
    session_failure_domain,
    session_failure_names,
)
from nika.evaluator.validity import read_optional_artifact, validity_rates
from nika.incident import HEALTHY_FAILURE, join_failure_label
from nika.task_identity import parse_task_selector
from nika.utils.session_artifacts import RUN_FILENAME, read_json_record
from nika.workflows.benchmark.trials import Trial, expand_task_trials
from nika.workflows.leaderboard.aggregate import (
    aggregate_trial_results,
    build_rca_confusion,
    trial_metric,
)
from nika.workflows.leaderboard.schema import PRIMARY_METRIC, TrialResult
from nika.workflows.leaderboard.trial_results import (
    ScoringMismatch,
    TrialResultError,
    trial_result_from_dir,
)

# Metric families the report can rank breakdown rows by.
REPORT_METRICS = ("rca_f1", "localization_f1", "detection_score")

# Breakdown dimensions, in default display order.
GROUP_DIMENSIONS = ("domain", "env", "problem", "size")

_GROUP_LABELS = {
    "domain": "failure domain",
    "env": "scenario / net env",
    "problem": "failure (root cause)",
    "size": "topology size",
}

_UNKNOWN = "<unknown>"


@dataclass
class MetricStats:
    """Means for one slice of trials, in the engine's units."""

    n_trials: int = 0
    n_agent_failed: int = 0
    rca_f1: float = 0.0
    localization_f1: float = 0.0
    detection_score: float = 0.0
    extra_metrics: dict[str, float] = field(default_factory=dict)

    def value(self, metric: str) -> float:
        if metric in self.extra_metrics:
            return self.extra_metrics[metric]
        return float(getattr(self, metric))


@dataclass
class GroupRow:
    key: str
    stats: MetricStats


@dataclass
class Breakdown:
    dimension: str
    label: str
    rows: list[GroupRow] = field(default_factory=list)


@dataclass
class ConfusionRow:
    gt: str
    predicted: str
    count: int


@dataclass
class SummaryReport:
    """Everything a renderer needs; no formatting decisions baked in."""

    result_dir: str
    primary_metric: str = PRIMARY_METRIC
    main_score: float | None = None
    agent_types: list[str] = field(default_factory=list)
    models: list[str] = field(default_factory=list)

    # Run health.
    n_trials_present: int = 0
    n_trials_expected: int = 0
    n_success: int = 0
    n_agent_failed: int = 0
    n_unreadable: int = 0
    expected_is_known: bool = False
    status_counts: dict[str, int] = field(default_factory=dict)
    submission_rate: float = 0.0
    conditional_mean_rca_f1: float | None = None
    conditional_mean_localization_f1: float | None = None
    conditional_mean_detection_score: float | None = None

    # Headline means over every trial, missing expected trials counted as 0.
    mean_rca_f1: float = 0.0
    mean_localization_f1: float = 0.0
    mean_detection_score: float = 0.0

    # Fault vs. healthy (no-fault control) split, over present trials.
    fault_stats: MetricStats = field(default_factory=MetricStats)
    healthy_stats: MetricStats = field(default_factory=MetricStats)

    breakdowns: list[Breakdown] = field(default_factory=list)
    confusion: list[ConfusionRow] = field(default_factory=list)
    n_missing_prediction: int = 0

    # Cost.
    token_totals: dict[str, int] = field(default_factory=dict)
    steps_totals: dict[str, int] = field(default_factory=dict)

    # Run-validity gates: trials per flag (see ``nika.evaluator.validity``).
    validity_counts: dict[str, int] = field(default_factory=dict)
    validity_rates: dict[str, float] = field(default_factory=dict)

    # Metric families that were entirely absent (e.g. llm_judge_* with no judge run).
    empty_metric_families: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        # Preserve the default report shape for the built-in RCA score.
        def fields(items):
            result = dict(items)
            if result.get("main_score") is None:
                result.pop("main_score", None)
            if not result.get("extra_metrics"):
                result.pop("extra_metrics", None)
            return result

        return asdict(self, dict_factory=fields)


@dataclass(frozen=True)
class _TrialRecord:
    """One trial plus the report-only dimensions the leaderboard does not carry."""

    result: TrialResult
    is_healthy: bool
    failure_domain: str
    topo_size: str
    agent_type: str
    model: str


def _stats_for(records: list[_TrialRecord], primary: str) -> MetricStats:
    """Use the same per-trial contributions as the leaderboard."""
    denom = max(len(records), 1)
    stats = MetricStats(
        n_trials=len(records),
        n_agent_failed=sum(1 for r in records if r.result.outcome != "success"),
    )
    for metric in dict.fromkeys((*REPORT_METRICS, primary)):
        value = sum(trial_metric(r.result, metric) for r in records) / denom
        if metric in REPORT_METRICS:
            setattr(stats, metric, value)
        else:
            stats.extra_metrics[metric] = value
    return stats


def _breakdown(
    records: list[_TrialRecord],
    dimension: str,
    *,
    metric: str,
    primary: str,
) -> Breakdown:
    keyed: dict[str, list[_TrialRecord]] = {}
    for record in records:
        if dimension == "domain":
            key = record.failure_domain
        elif dimension == "env":
            key = record.result.scenario
        elif dimension == "problem":
            key = record.result.failure
        else:
            key = record.topo_size
        keyed.setdefault(key or _UNKNOWN, []).append(record)

    rows = [
        GroupRow(key=key, stats=_stats_for(group, primary))
        for key, group in keyed.items()
    ]
    # Worst-performing last so a truncated view still shows the strong slices.
    rows.sort(key=lambda row: (-row.stats.value(metric), row.key))
    return Breakdown(
        dimension=dimension,
        label=_GROUP_LABELS.get(dimension, dimension),
        rows=rows,
    )


def _empty_metric_families(session_dirs: list[Path]) -> list[str]:
    """Report which optional metric families produced no data at all."""
    families: list[str] = []
    if not any((d / LLM_JUDGE_FILENAME).is_file() for d in session_dirs):
        families.append("llm_judge_*")
    return families


def _expected_trial_count(run_cfg: dict[str, Any]) -> int | None:
    """Expected trial count (``case_count * n_trials``) from the run config."""
    case_count = run_cfg.get("case_count")
    n_trials = run_cfg.get("n_trials")
    if (
        isinstance(case_count, int)
        and isinstance(n_trials, int)
        and case_count > 0
        and n_trials > 0
    ):
        return case_count * n_trials
    return None


def _report_dimensions(
    scoring: dict, metric: str | None, dimensions: tuple[str, ...] | list[str]
) -> tuple[str, str]:
    primary = scoring.get("leaderboard_primary", PRIMARY_METRIC)
    if (
        not isinstance(primary, str)
        or not primary.strip()
        or primary in RESERVED_METRIC_KEYS
    ):
        raise ValueError(f"Invalid leaderboard_primary {primary!r}")
    if metric is None:
        metric = primary
    if metric not in REPORT_METRICS and metric != primary:
        raise ValueError(
            f"Unknown report metric {metric!r}; expected one of {', '.join(dict.fromkeys((*REPORT_METRICS, primary)))}"
        )
    unknown_dims = [d for d in dimensions if d not in GROUP_DIMENSIONS]
    if unknown_dims:
        raise ValueError(
            f"Unknown group dimension(s) {', '.join(unknown_dims)}; "
            f"expected from {', '.join(GROUP_DIMENSIONS)}"
        )

    return primary, metric


def _report_tasks(
    run_cfg: dict,
    scoring: dict,
    session_dirs: list[Path],
    trial_grid: list[Trial] | None,
    n_trials_expected: int | None,
):
    """Keep release repeats for a complete grid and average only selected repeats for a filter."""
    from nika.release.catalog import list_releases, load_release
    from nika.release.provenance import pinned_run_engine
    from nika.workflows.leaderboard.release_check import (
        aggregation_rows,
        release_trials,
        submission_trials,
    )

    task_rows = None
    trials_per_task = None
    catalog = None
    aggregation = scoring.get("aggregation", "trial")
    if aggregation == "task":
        if trial_grid is None and "local_task_list" in run_cfg:
            saved = TaskList.model_validate(run_cfg["local_task_list"])
            repeats = run_cfg.get("n_trials")
            if (
                pinned_run_engine(run_cfg) is not None
                or type(repeats) is not int
                or repeats < 1
                or saved.release != run_cfg.get("version")
                or saved.split != run_cfg.get("split")
                or saved.task_file_sha256 != run_cfg.get("split_sha256")
                or len(saved.tasks) != run_cfg.get("case_count")
                or len({task.task_id for task in saved.tasks}) != len(saved.tasks)
            ):
                raise ValueError("Saved task list does not match the run")
            trial_grid = expand_task_trials(saved.tasks, repeats)
        if trial_grid is None:
            version = run_cfg.get("version")
            if version not in list_releases() or not run_cfg.get("split"):
                raise ValueError(
                    "Task aggregation requires the run's local release and split"
                )
            release = load_release(version, split=run_cfg["split"], read_tasks=None)
            if expected_hash := run_cfg.get("split_sha256"):
                digest = (
                    release.splits[release.split].get("sha256")
                    or hashlib.sha256(release.cases_path.read_bytes()).hexdigest()
                )
                if expected_hash != digest:
                    raise ValueError("Run split hash does not match the local release")
            if release.scoring != scoring or release.n_trials != run_cfg.get(
                "n_trials"
            ):
                raise ValueError(
                    "Run scoring or trial count does not match the release"
                )
            trial_grid = release_trials(release)
        present = {path.name for path in session_dirs}
        trials = submission_trials(trial_grid, present)
        if n_trials_expected is None or n_trials_expected == len(trials):
            n_trials_expected = len(trials)
            trials_per_task = run_cfg["n_trials"]
        else:
            # A filtered summary averages only the selected repeats of each task.
            keys = {trial.case_key for trial in trials if trial.trial_id in present}
            trials = [trial for trial in trials if trial.case_key in keys]
        task_rows = aggregation_rows(scoring, trials)
        catalog = {trial.trial_id: trial for trial in trials}
    elif aggregation != "trial":
        raise ValueError(f"Unknown aggregation {aggregation!r}")

    return catalog, task_rows, trials_per_task, n_trials_expected


def _read_trials(
    session_dirs: list[Path], scoring: dict, catalog: dict[str, Trial] | None
) -> tuple[list[_TrialRecord], int]:
    from nika.workflows.leaderboard.release_check import trial_row

    records: list[_TrialRecord] = []
    n_unreadable = 0

    for session_dir in session_dirs:
        if catalog is not None and session_dir.name not in catalog:
            continue
        path = session_dir / RUN_FILENAME
        run_meta = read_json_record(path)
        if run_meta is None:
            if path.exists():
                raise ValueError(f"Cannot read {path} as a JSON object")
            run_meta = {}
        if catalog is not None:
            trial = catalog[session_dir.name]
            case_key, trial_index = trial.case_key, trial.trial_index
            row = trial_row(trial)
            scenario, failure = row["scenario"], str(row["failure"])
        else:
            case_key, trial_index = parse_task_selector(session_dir.name)
            scenario = str(run_meta.get("scenario_name") or _UNKNOWN)
            failure = (
                join_failure_label(session_failure_names(run_meta)) or HEALTHY_FAILURE
            )
        try:
            result = trial_result_from_dir(
                trial_id=session_dir.name
                if trial_index is not None
                else str(run_meta.get("session_id") or session_dir.name),
                case_key=case_key,
                trial_index=trial_index or 1,
                scenario=scenario,
                failure=failure,
                session_dir=session_dir,
                scoring_id=scoring.get("id"),
            )
        except ScoringMismatch:
            raise
        except (TrialResultError, json.JSONDecodeError, OSError):
            # A session without a usable outcome cannot be scored either way;
            # count it so the run-health line stays honest.
            n_unreadable += 1
            continue

        truth = read_optional_artifact(session_dir / GROUND_TRUTH_FILENAME)
        domain = str(truth.get("failure_domain") or "").strip()
        records.append(
            _TrialRecord(
                result=result,
                is_healthy=failure == HEALTHY_FAILURE,
                failure_domain=domain or session_failure_domain(run_meta) or _UNKNOWN,
                topo_size=str(run_meta.get("scenario_topo_size") or "") or _UNKNOWN,
                agent_type=str(run_meta.get("agent_type") or ""),
                model=str(run_meta.get("model") or ""),
            )
        )

    return records, n_unreadable


def build_summary_report(
    session_dirs: list[Path],
    *,
    result_dir: str | Path,
    metric: str | None = None,
    dimensions: tuple[str, ...] | list[str] = GROUP_DIMENSIONS,
    n_trials_expected: int | None = None,
    trial_grid: list[Trial] | None = None,
    include_confusion: bool = True,
) -> SummaryReport:
    """Aggregate ``session_dirs`` into a ``SummaryReport``.

    ``n_trials_expected`` sets the headline denominator so trials that never
    landed count as 0, matching leaderboard scoring. When ``None`` it is read
    from the result-dir run config; callers that filtered the session set must
    pass the present count instead. A live run supplies its trial grid so the
    report can reuse the task metadata already received from the engine.
    """
    from nika.release.catalog import load_run_record

    root = Path(result_dir)
    run_cfg = load_run_record(root) or {}
    scoring = run_cfg.get("scoring") or {}
    primary, metric = _report_dimensions(scoring, metric, dimensions)
    catalog, task_rows, trials_per_task, n_trials_expected = _report_tasks(
        run_cfg, scoring, session_dirs, trial_grid, n_trials_expected
    )
    records, n_unreadable = _read_trials(session_dirs, scoring, catalog)
    if n_trials_expected is None:
        n_trials_expected = _expected_trial_count(run_cfg)
    expected_is_known = n_trials_expected is not None
    expected = max(int(n_trials_expected or 0), len(records))

    trial_results = [r.result for r in records]
    aggregated = aggregate_trial_results(
        trial_results,
        n_trials_expected=expected,
        primary_metric=primary,
        task_rows=task_rows,
        trials_per_task=trials_per_task,
    )

    fault_records = [r for r in records if not r.is_healthy]
    healthy_records = [r for r in records if r.is_healthy]

    report = SummaryReport(
        result_dir=str(root),
        primary_metric=aggregated.primary_metric,
        main_score=aggregated.main_score,
        agent_types=sorted({r.agent_type for r in records if r.agent_type}),
        models=sorted({r.model for r in records if r.model}),
        n_trials_present=len(records),
        n_trials_expected=expected,
        n_success=aggregated.n_success,
        n_agent_failed=aggregated.n_agent_failed,
        n_unreadable=n_unreadable,
        expected_is_known=expected_is_known,
        status_counts=dict(aggregated.status_counts),
        submission_rate=aggregated.submission_rate,
        conditional_mean_rca_f1=aggregated.conditional_mean_rca_f1,
        conditional_mean_localization_f1=aggregated.conditional_mean_localization_f1,
        conditional_mean_detection_score=aggregated.conditional_mean_detection_score,
        mean_rca_f1=aggregated.mean_rca_f1,
        mean_localization_f1=aggregated.mean_localization_f1,
        mean_detection_score=aggregated.mean_detection_score,
        fault_stats=_stats_for(fault_records, primary),
        healthy_stats=_stats_for(healthy_records, primary),
        token_totals=dict(aggregated.token_totals),
        steps_totals=dict(aggregated.steps_totals),
        validity_counts=dict(aggregated.validity_counts),
        validity_rates=validity_rates(aggregated.validity_counts, len(records)),
        empty_metric_families=_empty_metric_families(session_dirs),
    )

    # Breakdowns cover fault cases only: RCA/localization are undefined for
    # healthy controls, which get their own headline row instead.
    report.breakdowns = [
        _breakdown(fault_records, dimension, metric=metric, primary=primary)
        for dimension in dimensions
        if fault_records
    ]

    if include_confusion and fault_records:
        confusion = build_rca_confusion([r.result for r in fault_records])
        report.confusion = [
            ConfusionRow(gt=pair.gt, predicted=pair.predicted, count=pair.count)
            for pair in confusion.pairs
        ]
        report.n_missing_prediction = confusion.n_missing_prediction

    return report
