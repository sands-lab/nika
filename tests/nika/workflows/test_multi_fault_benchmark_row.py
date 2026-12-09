"""Unit tests for multi-fault benchmark row normalization."""

from __future__ import annotations

import pytest

from nika.workflows.benchmark.load_config import normalize_benchmark_row
from nika.workflows.benchmark.resume import benchmark_row_fingerprint
from nika.workflows.benchmark.task_label import format_task_label

pytestmark = pytest.mark.contract


def test_normalize_multi_fault_row() -> None:
    row = normalize_benchmark_row(
        {
            "scenario": "dc_clos",
            "topo_size": "s",
            "problems": [
                "mtu_mismatch",
                "icmp_frag_needed_filter_misconfiguration",
            ],
            "inject": {
                "mtu_mismatch": {
                    "host_name": "leaf_router_0_1",
                    "intf_name": "eth2",
                    "mtu": "500",
                },
                "icmp_frag_needed_filter_misconfiguration": {
                    "host_name": "leaf_router_0_1",
                },
            },
        }
    )
    assert row["problems"] == [
        "mtu_mismatch",
        "icmp_frag_needed_filter_misconfiguration",
    ]
    assert row["problem"] == ("mtu_mismatch+icmp_frag_needed_filter_misconfiguration")
    assert isinstance(row["inject"]["mtu_mismatch"], dict)


def test_task_label_for_multi_fault_problem() -> None:
    label = format_task_label(
        "dc_clos",
        "mtu_mismatch+icmp_frag_needed_filter_misconfiguration",
        "s",
    )
    assert label == "dc_clos_s_mtu_mismatch+icmp_frag_needed_filter_misconfiguration"


def test_fingerprint_includes_nested_inject() -> None:
    row = normalize_benchmark_row(
        {
            "scenario": "dc_clos",
            "topo_size": "s",
            "problems": ["link_down", "host_missing_ip"],
            "inject": {
                "link_down": {"host_name": "client_0", "intf_name": "eth0"},
                "host_missing_ip": {
                    "host_name": "webserver0_pod0",
                    "intf_name": "eth0",
                },
            },
        }
    )
    fp_a = benchmark_row_fingerprint(row)
    fp_b = benchmark_row_fingerprint(dict(row))
    assert fp_a == fp_b


def _repeated_link_row() -> dict:
    from nika.problems.combinations import get_combination

    return normalize_benchmark_row(
        get_combination("redundant_links_both_lost").rows()[0]
    )


def test_repeated_placements_keep_separate_parameters_and_identity() -> None:
    from copy import deepcopy

    from nika.problems.combinations import task_placement
    from nika.workflows.benchmark.multi_fault import nested_inject_map

    row = _repeated_link_row()
    assert row["problems"] == ["link_down", "link_down"]
    first, second = (row["inject"][k] for k in ("link_down[1]", "link_down[2]"))
    assert first != second
    assert nested_inject_map(row) == task_placement(row) == row["inject"]
    fingerprints = {benchmark_row_fingerprint(row)}
    for key in ("link_down[1]", "link_down[2]"):
        moved = deepcopy(row)
        moved["inject"][key]["intf_name"] = "eth9"
        fingerprints.add(benchmark_row_fingerprint(moved))
    assert len(fingerprints) == 3


def test_repeated_placements_keep_separate_ground_truth_and_records() -> None:
    from nika.problems.multi import MultiFaultParams
    from nika.problems.rca.inventory import load_offline_net_env
    from nika.problems.rca.materialize import ground_truth_for_multi_case
    from nika.problems.registry import get_problem_instance

    row = _repeated_link_row()
    env = load_offline_net_env(row["scenario"], row["topo_size"])
    truth = ground_truth_for_multi_case(
        problems=row["problems"],
        params=row["inject"],
        scenario=row["scenario"],
        topo_size=row["topo_size"],
        net_env=env,
    )
    assert len({cause.resource_id for cause in truth.root_causes}) == 2
    problem = get_problem_instance(
        row["problems"], row["scenario"], topo_size=row["topo_size"]
    )
    assert problem.problem_names == ["link_down[1]", "link_down[2]"]
    params = problem.resolve_params(row["inject"])
    assert isinstance(params, MultiFaultParams)
    assert [params.sub_params[key].intf_name for key in problem.problem_names] == [
        row["inject"][key]["intf_name"] for key in problem.problem_names
    ]
