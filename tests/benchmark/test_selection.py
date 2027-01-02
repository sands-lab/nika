from __future__ import annotations

import pytest

from nika.failures.registry import (
    compatible_columns,
    failure_classes,
    get_failure_class,
)
from nika.incident import HEALTHY_FAILURE
from nika.release.candidate_context import (
    collapse_candidates,
    deployment_environment_key,
    selection_context_key,
)
from nika.workflows.benchmark.coverage_report import build_coverage_report
from nika.workflows.benchmark.selection import (
    baseline_one_per_failure,
    compute_gain,
    select_benchmark_cases,
)

pytestmark = pytest.mark.contract


def _synthetic_pool() -> list[dict]:
    rows = []
    for scenario in ("dc_clos", "campus_lan", "enterprise_branch"):
        for failure in ("link_down", "link_flap", "bgp_hijacking"):
            for size in ("s", "m"):
                rows.append(
                    {
                        "scenario": scenario,
                        "failure": failure,
                        "topo_size": size,
                        "inject": {"host_name": "host_a", "intf_name": "eth0"},
                        "root_causes": [
                            {
                                "resource": {
                                    "kind": "interface",
                                    "node": "host_a",
                                    "name": "eth0",
                                },
                                "fault_type": failure,
                            }
                        ],
                        "candidate_option_id": f"{failure}-{scenario}-{size}",
                    }
                )
        rows.append(
            {
                "scenario": scenario,
                "failure": HEALTHY_FAILURE,
                "topo_size": "s",
                "inject": {},
                "root_causes": [],
                "candidate_option_id": f"healthy-{scenario}",
            }
        )
    return rows


def test_selection_prefers_opposite_backend_for_second_env() -> None:
    # A second Kathara environment competes with switching backends on Abilene.
    pool = []
    for scenario, backend, profile, host, port in (
        ("isp_abilene", "kathara", "frr", "Atlanta", "eth1"),
        ("isp_abilene", "containerlab", "nokia_srlinux", "Atlanta", "e1-1"),
        ("isp_polska", "kathara", "frr", "Warsaw", "eth1"),
    ):
        for failure in ("link_down", HEALTHY_FAILURE):
            pool.append(
                {
                    "scenario": scenario,
                    "failure": failure,
                    "topo_size": "s",
                    "igp": "isis",
                    "bgp_mode": "ibgp_rr",
                    "rpki": False,
                    "backend": backend,
                    "device_profile": profile,
                    "inject": {}
                    if failure == HEALTHY_FAILURE
                    else {"host_name": host, "intf_name": port},
                    "candidate_option_id": f"{failure}-{scenario}-{backend}",
                }
            )
    cases, _ = select_benchmark_cases(pool, seed=42)
    backends = sorted(row["backend"] for row in cases if row["failure"] == "link_down")
    assert backends == ["containerlab", "kathara"]


def test_selection_matches_controls_and_exports_independent_tasks() -> None:
    pool = _synthetic_pool()
    cases, state = select_benchmark_cases(pool, seed=7)
    assert cases == select_benchmark_cases(list(reversed(pool)), seed=7)[0]
    assert len(cases) < len(pool)
    faulty = [row for row in cases if row["failure"] != HEALTHY_FAILURE]
    assert {row["failure"] for row in faulty} == {
        "link_down",
        "link_flap",
        "bgp_hijacking",
    }
    assert state.healthy_environment == {
        deployment_environment_key(row) for row in faulty
    }
    assert len({selection_context_key(row) for row in faulty}) == len(faulty)
    assert compute_gain(faulty[0], state) < 0
    faulty[0]["root_causes"][0]["resource"]["node"] = "edited"
    assert state.selected[0]["root_causes"][0]["resource"]["node"] == "host_a"
    state.selected[0]["root_causes"][0]["resource"]["node"] = "changed"
    assert cases != select_benchmark_cases(pool, seed=7)[0]
    assert all(
        row["root_causes"][0]["resource"]["node"] == "host_a"
        for row in pool
        if row["root_causes"]
    )


def test_selection_rejects_failure_without_matched_healthy_control() -> None:
    pool = [
        row
        for row in _synthetic_pool()
        if row["topo_size"] == "m" or row["failure"] == HEALTHY_FAILURE
    ]
    with pytest.raises(ValueError, match="no environment-matched healthy control"):
        select_benchmark_cases(pool)


def test_coverage_beats_baseline_on_synthetic_pool() -> None:
    pool = _synthetic_pool()
    cases, _ = select_benchmark_cases(pool, seed=42)
    baseline = baseline_one_per_failure(pool)
    assert len(baseline) == 3
    assert all(row["failure"] != HEALTHY_FAILURE for row in baseline)
    report = build_coverage_report(selected_cases=cases, pool_candidates=pool)
    comparison = report["comparison_vs_baseline"]
    assert comparison["failure_scenario_pairs_delta"] >= 0
    assert comparison["scenario_scale_pairs_delta"] >= 0
    assert report["selection_contract"]["passed"] is True
    assert report["healthy_control_coverage"]["coverage_rate"] == 1.0

    incomplete = [row for row in cases if row["failure"] != HEALTHY_FAILURE]
    failed = build_coverage_report(selected_cases=incomplete, pool_candidates=pool)
    assert not failed["selection_contract"]["passed"]
    assert failed["healthy_control_coverage"]["missing_environments"]

    for extra in (cases[0], dict(cases[0], topo_size="l")):
        invalid = build_coverage_report(
            selected_cases=[*cases, extra], pool_candidates=pool
        )
        assert not invalid["selection_contract"]["passed"]
        assert invalid["scenario_scale_coverage"] == report["scenario_scale_coverage"]


def test_real_catalog_selection_constraints(bundled_candidates) -> None:
    collapsed = collapse_candidates(bundled_candidates)
    cases, _state = select_benchmark_cases(collapsed, seed=42)
    registry = {name for name in failure_classes() if compatible_columns(name)}
    selected = {
        row["failure"]: get_failure_class(row["failure"])
        for row in cases
        if row["failure"] != HEALTHY_FAILURE
    }
    missing = sorted(name for name, cls in selected.items() if cls is None)
    assert not missing, (
        f"Unregistered failures selected from the working pool: {missing}"
    )
    selected_failures = {cls.root_cause_name for cls in selected.values()}
    assert registry <= selected_failures
    assert len(cases) < len(collapsed)
    healthy_environments = {
        deployment_environment_key(row)
        for row in cases
        if row["failure"] == HEALTHY_FAILURE
    }
    environments_by_failure: dict[str, set[tuple]] = {}
    feasible_environments_by_failure: dict[str, set[tuple]] = {}
    pool_healthy_environments = {
        deployment_environment_key(row)
        for row in collapsed
        if row["failure"] == HEALTHY_FAILURE
    }
    for row in collapsed:
        if row["failure"] == HEALTHY_FAILURE:
            continue
        environment = deployment_environment_key(row)
        if environment in pool_healthy_environments:
            feasible_environments_by_failure.setdefault(row["failure"], set()).add(
                environment
            )
    for row in cases:
        if row["failure"] == HEALTHY_FAILURE:
            continue
        environment = deployment_environment_key(row)
        environments_by_failure.setdefault(row["failure"], set()).add(environment)
        assert environment in healthy_environments
    for failure, feasible in feasible_environments_by_failure.items():
        assert len(environments_by_failure[failure]) == min(2, len(feasible))
    scales = {row.get("topo_size") or "fixed" for row in cases}
    assert {"s", "m", "l"} & scales
    for row in cases:
        assert "scenario" in row and "failure" in row
