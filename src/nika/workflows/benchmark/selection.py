"""Coverage-guided greedy selection of benchmark cases."""

from __future__ import annotations

import random
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from nika.incident import is_healthy_case
from nika.net_env.net_env_pool import scenario_containerlab_router_count
from nika.release.candidate_context import (
    deployment_environment_key,
    failure_domain_for,
    normalize_topo_scale,
    row_to_case,
)

GAIN_FAILURE_SCENARIO = 100
GAIN_SCENARIO_SCALE = 50
GAIN_DOMAIN_SCALE = 50
PENALTY_DUPLICATE_CONTEXT = 10_000
MAX_FAILURE_ENVIRONMENTS = 2


@dataclass
class CoverageState:
    failure_scenario: set[tuple[str, str]] = field(default_factory=set)
    scenario_scale: set[tuple[str, str]] = field(default_factory=set)
    failure_domain_scale: set[tuple[str, str]] = field(default_factory=set)
    healthy_environment: set[tuple[str, str, str, str, bool, str, str]] = field(
        default_factory=set
    )
    failure_pick_count: Counter[str] = field(default_factory=Counter)
    environments_by_failure: dict[
        str, set[tuple[str, str, str, str, bool, str, str]]
    ] = field(default_factory=dict)
    selected: list[dict[str, Any]] = field(default_factory=list)
    scale_counts: Counter[str] = field(default_factory=Counter)
    scenario_counts: Counter[str] = field(default_factory=Counter)

    def add(self, candidate: dict[str, Any]) -> None:
        self.selected.append(candidate)
        failure = str(candidate["failure"])
        scenario = str(candidate["scenario"])
        scale = normalize_topo_scale(candidate)
        environment = deployment_environment_key(candidate)
        self.scale_counts[scale] += 1
        self.scenario_counts[scenario] += 1
        self.scenario_scale.add((scenario, scale))

        if is_healthy_case(failure):
            self.healthy_environment.add(environment)
            return

        self.failure_scenario.add((failure, scenario))
        if domain := failure_domain_for(failure):
            self.failure_domain_scale.add((domain, scale))
        self.failure_pick_count[failure] += 1
        self.environments_by_failure.setdefault(failure, set()).add(environment)


def compute_gain(candidate: dict[str, Any], state: CoverageState) -> int:
    failure = str(candidate["failure"])
    scenario = str(candidate["scenario"])
    scale = normalize_topo_scale(candidate)

    if is_healthy_case(failure):
        return (
            1
            if deployment_environment_key(candidate) not in state.healthy_environment
            else 0
        )

    if deployment_environment_key(candidate) in state.environments_by_failure.get(
        failure, ()
    ):
        return -PENALTY_DUPLICATE_CONTEXT

    count = state.failure_pick_count[failure]
    if count >= MAX_FAILURE_ENVIRONMENTS:
        return -PENALTY_DUPLICATE_CONTEXT

    gain = 0
    if (failure, scenario) not in state.failure_scenario:
        gain += GAIN_FAILURE_SCENARIO
    if (scenario, scale) not in state.scenario_scale:
        gain += GAIN_SCENARIO_SCALE
    domain = failure_domain_for(failure)
    if domain and (domain, scale) not in state.failure_domain_scale:
        gain += GAIN_DOMAIN_SCALE
    return gain


def _containerlab_size_score(candidate: dict[str, Any]) -> int:
    """Prefer fewer routers when choosing Containerlab variants."""
    if str(candidate.get("backend") or "") != "containerlab":
        return 0
    nodes = scenario_containerlab_router_count(str(candidate.get("scenario") or ""))
    return 0 if nodes is None else nodes


def _tie_key(candidate: dict[str, Any], state: CoverageState) -> tuple[Any, ...]:
    scenario = str(candidate["scenario"])
    scale = normalize_topo_scale(candidate)
    return (
        -compute_gain(candidate, state),
        _containerlab_size_score(candidate),
        0
        if scale == "fixed"
        else state.scale_counts[scale] * 10 + {"s": 0, "m": 1, "l": 2}.get(scale, 0),
        state.scenario_counts[scenario],
        int(candidate.get("selection_tie_rank") or 0),
    )


def select_benchmark_cases(
    candidates: list[dict[str, Any]],
    *,
    seed: int = 42,
) -> tuple[list[dict[str, Any]], CoverageState]:
    """Run coverage-guided selection over collapsed candidates."""
    pool = [row.copy() for row in candidates]
    rng = random.Random(seed)
    seeded_order = sorted(
        pool, key=lambda row: str(row.get("candidate_option_id") or "")
    )
    rng.shuffle(seeded_order)
    for rank, row in enumerate(seeded_order):
        row["selection_tie_rank"] = rank

    controls = {
        deployment_environment_key(row): row
        for row in pool
        if is_healthy_case(row["failure"])
    }
    by_failure: dict[str, list[dict[str, Any]]] = {}
    for row in pool:
        if not is_healthy_case(row["failure"]):
            choices = by_failure.setdefault(row["failure"], [])
            if deployment_environment_key(row) in controls:
                choices.append(row)
    if not by_failure:
        raise ValueError("No fault candidates available for selection")
    missing = sorted(name for name, rows in by_failure.items() if not rows)
    if missing:
        raise ValueError(
            f"Failures have no environment-matched healthy control: {missing}"
        )

    # First cover every failure, then add distinct environments. Prefer stacks
    # that cover both backends when the available environments allow it.
    state = CoverageState()
    used_backends: dict[str, set[str]] = {}
    for turn in range(MAX_FAILURE_ENVIRONMENTS):
        for failure, rows in sorted(by_failure.items()):
            picked = state.environments_by_failure.get(failure, set())
            remaining = [r for r in rows if deployment_environment_key(r) not in picked]
            if not remaining:
                continue
            used = used_backends.setdefault(failure, set())
            unused = {r["backend"] for r in remaining if r.get("backend")} - used
            if len(unused) >= 2 or (turn and unused):
                remaining = [r for r in remaining if r.get("backend") in unused]
            best = min(remaining, key=lambda row: _tie_key(row, state))
            state.add(best)
            if best.get("backend"):
                used.add(best["backend"])

    environments = {deployment_environment_key(row) for row in state.selected}
    for environment in sorted(environments):
        state.add(controls[environment])

    state.selected = deepcopy(state.selected)
    cases = [row_to_case(row) for row in state.selected]
    return cases, state


def baseline_one_per_failure(
    candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Pick one canonical case per failure for coverage comparison."""
    pool = (row for row in candidates if not is_healthy_case(row["failure"]))
    by_failure: dict[str, dict[str, Any]] = {}
    for row in sorted(
        pool, key=lambda item: str(item.get("candidate_option_id") or "")
    ):
        failure = str(row["failure"])
        by_failure.setdefault(failure, row)
    return [row_to_case(row) for row in by_failure.values()]
