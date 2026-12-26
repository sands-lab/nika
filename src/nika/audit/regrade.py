"""Re-grade a trial from ``submission.json`` and ``ground_truth.json``.

``nika leaderboard validate`` recomputes aggregates from per-trial results but
trusts the per-trial scores. The audit re-scores each trial with its benchmark
engine and names the cause of any difference: a known scoring revision, or
nothing known (``unexplained``), which is a grading lead. It also flags F1
values that do not follow from the submitted precision and recall
(``inconsistent_metrics``), a sign the result was edited by hand.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from nika.audit.trace import Trial
from nika.benchmark_engine import EngineUnsupported
from nika.engine_protocol import LifecycleProtocol, TrialHandle
from nika.evaluator.score_status import PRIMARY_METRIC
from nika.evaluator.scoring import (
    GradingError,
    parse_is_anomaly,
    parse_root_causes,
    resource_within,
)
from nika.workflows.benchmark.engine_lifecycle import recorded_release, trial_scorer

_TOLERANCE = 1e-6


def numeric_score(value: Any) -> float | int | None:
    """Exclude invalid package values from averages and JSON evidence."""
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        return value
    return None


def _cause(trial: Trial) -> str:
    sub, gt = trial.submission, trial.ground_truth
    preds = parse_root_causes(sub) or []
    truths = parse_root_causes(gt) or []
    if (
        not truths
        and not preds
        and parse_is_anomaly(sub.get("is_anomaly")) is not False
    ):
        return "healthy_credit"
    predicted = [p.resource for p in preds if p.resource is not None]
    actual = [t.resource for t in truths if t.resource is not None]
    if len(predicted) != len(preds) or len(actual) != len(truths):
        return "unexplained"
    truth_ids = {t.id for t in actual}
    if any(
        p.id not in truth_ids and resource_within(p, t)
        for p in predicted
        for t in actual
    ):
        return "containment"
    return "unexplained"


def _inconsistent(metrics: dict[str, Any]) -> list[dict[str, Any]]:
    """Submitted F1 values that do not follow from the submitted P and R."""
    rows = []
    for prefix in ("rca", "localization", "fault_type"):
        p, r, f1 = (
            numeric_score(metrics.get(f"{prefix}_{k}"))
            for k in ("precision", "recall", "f1")
        )
        if p is None or r is None or f1 is None:
            continue
        expected = 2 * p * r / (p + r) if p + r else 0.0
        if abs(expected - f1) > 1e-3:
            rows.append(
                {
                    "metric": f"{prefix}_f1",
                    "submitted": round(float(f1), 4),
                    "regraded": round(expected, 4),
                    "cause": "inconsistent_metrics",
                }
            )
    return rows


def regrade_trials(
    trials: list[Trial], *, release: str | None = None
) -> dict[str, list[dict[str, Any]]]:
    return regrade_package(trials, release=release)[1]


def regrade_package(
    trials: list[Trial], *, release: str | None = None
) -> tuple[str, dict[str, list[dict[str, Any]]]]:
    """Grade one package once, without mounting any of its files in Docker."""
    from nika.benchmark_engine.engine import BenchmarkEngine
    from nika.config import cache_dir
    from nika.release.catalog import load_release

    if not trials:
        return PRIMARY_METRIC, {}
    for trial in trials:
        for source in (trial.run, trial.ground_truth):
            version = source.get("benchmark_version")
            if version:
                if release and release != version:
                    raise EngineUnsupported(
                        "Conflicting benchmark versions in audit package"
                    )
                release = version
    release = release or recorded_release(trials[0].path)
    cache_dir().mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="nika-audit-", dir=cache_dir()) as temp:
        root = Path(temp)
        with trial_scorer(
            trials[0].path, BenchmarkEngine(), release=release, audit_root=root
        ) as scorer:
            # Only use a local release after trial_scorer has verified its pin.
            trusted = (
                load_release(release, split=None, read_tasks=False) if release else None
            )
            primary = trusted.primary_metric if trusted else PRIMARY_METRIC
            scoring_id = trusted.scoring["id"] if trusted else None
            return primary, {
                trial.trial_id: _regrade_trial(
                    trial,
                    scorer,
                    root / str(i),
                    release=release,
                    primary=primary,
                    scoring_id=scoring_id,
                )
                for i, trial in enumerate(trials)
            }


def _regrade_trial(
    trial: Trial,
    scorer: LifecycleProtocol,
    path: Path,
    *,
    release: str | None,
    primary: str | None = None,
    scoring_id: str | None = None,
) -> list[dict[str, Any]]:
    """Compare the submitted metrics to the engine's grade."""
    if not trial.submission or not trial.ground_truth:
        return []
    path.mkdir()
    (path / "submission.json").write_text(json.dumps(trial.submission))
    (path / "ground_truth.json").write_text(json.dumps(trial.ground_truth))
    try:
        scores = scorer.score(
            TrialHandle(session_id=path.name, trial_dir=str(path)), release=release
        )
        if scoring_id is not None and scores.scoring_id != scoring_id:
            raise EngineUnsupported(
                f"Engine returned scoring_id {scores.scoring_id!r} for trial "
                f"{trial.trial_id}, but the release requires {scoring_id!r}"
            )
        if scores.status != "scored":
            raise GradingError(scores.error or scores.status)
        regraded = scores.metrics
    except (GradingError, ValueError, TypeError) as exc:
        return [
            {
                "metric": "grading",
                "submitted": None,
                "regraded": None,
                "cause": "grading_error",
                "error": str(exc),
            }
        ]
    rule_based = scores.scoring_id == "rule-based"
    diffs = _inconsistent(trial.eval_metrics) if rule_based else []
    cause: str | None = None
    metrics = list(regraded)
    if primary and primary not in regraded:
        metrics.append(primary)
    for metric in metrics:
        raw = trial.eval_metrics.get(metric)
        submitted = numeric_score(raw)
        expected = regraded.get(metric)
        if (
            metric in trial.eval_metrics
            and raw is None
            and expected is None
            and metric != primary
        ):
            continue
        reason = "unexplained"
        if submitted is not None and expected is not None:
            if abs(submitted - expected) <= _TOLERANCE:
                continue
            if rule_based:
                cause = cause or _cause(trial)
                reason = cause
        diff = {
            "metric": metric,
            "submitted": round(submitted, 4) if submitted is not None else None,
            "regraded": round(expected, 4) if expected is not None else None,
            "cause": reason,
        }
        if metric not in trial.eval_metrics:
            diff["missing"] = "submitted"
        elif metric not in regraded:
            diff["missing"] = "regraded"
        elif raw is not None and submitted is None:
            diff["invalid"] = "submitted"
        diffs.append(diff)
    return diffs
