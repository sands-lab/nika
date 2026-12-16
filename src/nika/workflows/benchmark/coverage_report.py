"""Coverage summary reports for selected benchmark subsets."""

from __future__ import annotations

from typing import Any

from nika.net_env.isp.identity import ISP_OPTION_KEYS
from nika.release.candidate_context import MAJOR_SCENARIOS
from nika.workflows.benchmark.selection import (
    MAX_FAILURE_ENVIRONMENTS,
    CoverageState,
    baseline_one_per_failure,
)


def _coverage(rows: list[dict[str, Any]]) -> CoverageState:
    state = CoverageState()
    for row in rows:
        state.add(row)
    return state


def _summary(state: CoverageState) -> dict[str, Any]:
    faults = state.failure_pick_count.total()
    return {
        "total_cases": len(state.selected),
        "failure_cases": faults,
        "healthy_cases": len(state.selected) - faults,
        "failure_pick_counts": dict(sorted(state.failure_pick_count.items())),
        "scenario_counts": dict(sorted(state.scenario_counts.items())),
        "scale_counts": dict(sorted(state.scale_counts.items())),
        "failure_scenario_pairs": len(state.failure_scenario),
        "failure_environment_pairs": sum(
            map(len, state.environments_by_failure.values())
        ),
        "healthy_environment_controls": len(state.healthy_environment),
        "scenario_scale_pairs": len(state.scenario_scale),
        "failure_domain_scale_pairs": len(state.failure_domain_scale),
    }


def _rate(count: int, feasible: int) -> float:
    return round(count / feasible, 4) if feasible else 0.0


def _pairs(
    selected: set[tuple[str, str]], feasible: set[tuple[str, str]]
) -> dict[str, Any]:
    selected = selected & feasible
    return {
        "selected_pairs": len(selected),
        "feasible_pairs": len(feasible),
        "coverage_rate": _rate(len(selected), len(feasible)),
        "uncovered_feasible": [list(item) for item in sorted(feasible - selected)],
    }


def build_coverage_report(
    *,
    selected_cases: list[dict[str, Any]],
    pool_candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    pool = _coverage(pool_candidates)
    selected = _coverage(selected_cases)
    selected_summary = _summary(selected)
    baseline_summary = _summary(_coverage(baseline_one_per_failure(pool_candidates)))

    environments = set().union(*selected.environments_by_failure.values())
    missing = environments - selected.healthy_environment
    feasible = {
        name: choices & pool.healthy_environment
        for name, choices in pool.environments_by_failure.items()
    }
    chosen = selected.environments_by_failure
    repeatable = {name for name, choices in feasible.items() if len(choices) >= 2}
    violations = sorted(
        name for name in repeatable if len(chosen.get(name, set()) & feasible[name]) < 2
    )
    # Neither duplicates nor deployments outside the pool can satisfy coverage.
    covered = (
        bool(feasible)
        and chosen.keys() == feasible.keys()
        and all(
            rows <= feasible[name]
            and len(rows)
            == selected.failure_pick_count[name]
            <= MAX_FAILURE_ENVIRONMENTS
            for name, rows in chosen.items()
        )
    )
    controls_matched = (
        selected.healthy_environment == environments
        and selected_summary["healthy_cases"] == len(environments)
    )
    matched = len(environments) - len(missing)

    return {
        "summary": selected_summary,
        "failure_scenario_coverage": _pairs(
            selected.failure_scenario, pool.failure_scenario
        ),
        "cross_environment_repetition": {
            "environment_key": ["scenario", "topo_scale", *ISP_OPTION_KEYS],
            "repeatable_failures": len(repeatable),
            "satisfied_failures": len(repeatable) - len(violations),
            "single_environment_failures": sorted(
                name for name, choices in feasible.items() if len(choices) == 1
            ),
            "violations": violations,
        },
        "healthy_control_coverage": {
            "selected_failure_environments": len(environments),
            "matched_healthy_environments": matched,
            "coverage_rate": _rate(matched, len(environments)),
            "missing_environments": [list(item) for item in sorted(missing)],
        },
        "scenario_scale_coverage": _pairs(selected.scenario_scale, pool.scenario_scale),
        "failure_domain_scale_coverage": _pairs(
            selected.failure_domain_scale, pool.failure_domain_scale
        ),
        "baseline_one_failure_one_case": {
            "summary": baseline_summary,
            "failure_scenario_coverage_rate": _rate(
                baseline_summary["failure_scenario_pairs"], len(pool.failure_scenario)
            ),
            "scenario_scale_coverage_rate": _rate(
                baseline_summary["scenario_scale_pairs"], len(pool.scenario_scale)
            ),
        },
        "comparison_vs_baseline": {
            "failure_scenario_pairs_delta": (
                selected_summary["failure_scenario_pairs"]
                - baseline_summary["failure_scenario_pairs"]
            ),
            "scenario_scale_pairs_delta": (
                selected_summary["scenario_scale_pairs"]
                - baseline_summary["scenario_scale_pairs"]
            ),
            "total_cases_delta": (
                selected_summary["total_cases"] - baseline_summary["total_cases"]
            ),
        },
        "major_scenarios": {
            scenario: selected_summary["scenario_counts"].get(scenario, 0)
            for scenario in MAJOR_SCENARIOS
        },
        "selection_contract": {
            "all_failures_covered": covered,
            "cross_environment_repetition_satisfied": not violations,
            "healthy_controls_matched": controls_matched,
            "passed": covered and not violations and controls_matched,
        },
    }
