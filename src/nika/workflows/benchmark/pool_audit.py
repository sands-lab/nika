"""Static audit of benchmark candidate catalogs."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from nika.failures.rca.inventory import load_offline_net_env
from nika.failures.rca.materialize import (
    assert_root_causes_match,
    ground_truth_for_case,
)
from nika.failures.registry import failure_classes, get_failure_class
from nika.incident import is_healthy_case
from nika.net_env.deploy_options import DEPLOY_KEYS
from nika.release.candidate_context import (
    MAJOR_SCENARIOS,
    collapse_candidates,
    normalize_topo_scale,
    pool_context_key,
)
from nika.release.load_config import load_candidate_catalog


def _telemetry_flags(failure: str) -> list[str]:
    if is_healthy_case(failure):
        return []
    flags: list[str] = []
    cls = get_failure_class(failure)
    if cls is None:
        return ["unknown_failure"]
    description = str(getattr(cls, "description", "") or "")
    symptom = str(getattr(cls, "symptom_desc", "") or "")
    combined = f"{description} {symptom}".lower()
    for token in ("inject", "ground truth", "root cause", "fault_type"):
        if token in combined:
            flags.append(f"description_contains_{token.replace(' ', '_')}")
    if not flags:
        flags.append("telemetry_review_needed")
    return flags


def _ground_truth_check(
    row: dict[str, Any], env_cache: dict[tuple[Any, ...], Any]
) -> None:
    scenario = str(row["scenario"])
    topo_size = str(row.get("topo_size") or "")
    deploy_options: dict[str, Any] = {}
    for key in DEPLOY_KEYS:
        if key in row:
            deploy_options[key] = row[key]
    cache_key = (scenario, topo_size, *deploy_options.items())
    if cache_key not in env_cache:
        env_cache[cache_key] = load_offline_net_env(
            scenario, topo_size, **deploy_options
        )
    truth = ground_truth_for_case(
        failure=str(row["failure"]),
        params=dict(row.get("inject") or {}),
        scenario=scenario,
        topo_size=topo_size,
        net_env=env_cache[cache_key],
    )
    expected = row.get("root_causes") or []
    assert_root_causes_match(truth, expected)


def audit_candidate_pool(
    path: str, *, seed: int = 42
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return the audit and the exact candidates whose ground truth was checked."""
    raw_rows = load_candidate_catalog(path)
    registry_failures = failure_classes()
    env_cache: dict[tuple[Any, ...], Any] = {}

    row_issues: list[dict[str, Any]] = []
    # The loader already validates every static case. Retain only the first
    # diagnostics, even when a common fault has thousands of target options.
    diagnostic_count = 0
    scenarios_seen: set[str] = set()
    scale_counts: Counter[str] = Counter()
    failure_scenario: dict[str, set[str]] = defaultdict(set)
    for index, row in enumerate(raw_rows):
        scenario, failure = row["scenario"], row["failure"]
        scenarios_seen.add(scenario)
        scale_counts[normalize_topo_scale(row)] += 1
        if is_healthy_case(failure):
            continue
        failure_scenario[failure].add(scenario)
        diagnostic_count += 1
        if len(row_issues) < 200:
            row_issues.append(
                {
                    "index": index,
                    "option_id": row["candidate_option_id"],
                    "scenario": scenario,
                    "failure": failure,
                    "issues": [],
                    "warnings": [
                        f"telemetry:{flag}" for flag in _telemetry_flags(failure)
                    ],
                }
            )
    collapsed = collapse_candidates(raw_rows, seed=seed)
    gt_issues: list[dict[str, Any]] = []
    gt_passed = 0
    for row in collapsed:
        if is_healthy_case(row.get("failure")):
            gt_passed += 1
            continue
        try:
            _ground_truth_check(row, env_cache)
            gt_passed += 1
        except Exception as exc:  # noqa: BLE001
            gt_issues.append(
                {
                    "context": pool_context_key(row),
                    "option_id": row.get("candidate_option_id"),
                    "error": str(exc),
                }
            )

    recover_missing = sorted(
        failure
        for failure, cls in registry_failures.items()
        if not callable(getattr(cls, "recover_fault", None))
    )

    report = {
        "summary": {
            "total_rows": len(raw_rows),
            "passed_static_rows": len(raw_rows),
            "failed_static_rows": 0,
            "collapsed_contexts": len(collapsed),
            "ground_truth_passed_contexts": gt_passed,
            "ground_truth_failed_contexts": len(gt_issues),
            "unique_failures_in_pool": len(failure_scenario),
            "registry_failures": len(registry_failures),
            "missing_failures": sorted(
                registry_failures.keys() - failure_scenario.keys()
            ),
            "scenarios": len(scenarios_seen),
            "major_scenarios_present": sorted(set(MAJOR_SCENARIOS) & scenarios_seen),
            "major_scenarios_missing": sorted(set(MAJOR_SCENARIOS) - scenarios_seen),
            "recover_fault_missing_failures": recover_missing,
        },
        "scale_counts": dict(sorted(scale_counts.items())),
        "failure_scenario_counts": {
            failure: len(scenarios)
            for failure, scenarios in sorted(failure_scenario.items())
        },
        "row_issues": row_issues,
        "row_issues_truncated": diagnostic_count - len(row_issues),
        "ground_truth_issues": gt_issues[:200],
        "ground_truth_issues_truncated": max(0, len(gt_issues) - 200),
        "eligible_for_selection": not gt_issues,
    }
    return report, collapsed


def eligible_candidates(path: str, *, seed: int = 42) -> list[dict[str, Any]]:
    """Return collapsed, audit-passing candidates for selection."""
    report, candidates = audit_candidate_pool(path, seed=seed)
    summary = report["summary"]
    if not report["eligible_for_selection"]:
        raise ValueError(
            "Candidate pool failed audit: "
            f"static_failures={summary['failed_static_rows']}, "
            f"gt_failures={summary['ground_truth_failed_contexts']}"
        )
    if summary["missing_failures"]:
        raise ValueError(
            "Candidate pool is missing registry failures: "
            f"{summary['missing_failures']}"
        )
    return candidates
