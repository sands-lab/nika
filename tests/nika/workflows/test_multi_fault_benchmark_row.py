"""Unit tests for multi-fault benchmark row normalization."""

from __future__ import annotations

import pytest

from nika.release.load_config import normalize_benchmark_row
from nika.task_identity import benchmark_row_fingerprint
from nika.workflows.benchmark.task_label import format_task_label

pytestmark = pytest.mark.contract


def test_normalize_multi_fault_row() -> None:
    row = normalize_benchmark_row(
        {
            "scenario": "dc_clos",
            "topo_size": "s",
            "failures": [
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
    assert row["failures"] == [
        "mtu_mismatch",
        "icmp_frag_needed_filter_misconfiguration",
    ]
    assert row["failure"] == ("mtu_mismatch+icmp_frag_needed_filter_misconfiguration")
    assert isinstance(row["inject"]["mtu_mismatch"], dict)

    assert (
        format_task_label("dc_clos", row["failure"], "s")
        == f"dc_clos_s_{row['failure']}"
    )
    fp_a = benchmark_row_fingerprint(row)
    assert fp_a == benchmark_row_fingerprint(dict(row))
    row["inject"]["mtu_mismatch"]["mtu"] = "600"
    assert fp_a != benchmark_row_fingerprint(row)

    with pytest.raises(ValueError, match="No common backend"):
        normalize_benchmark_row(
            {
                "scenario": "min3clos",
                "failures": ["link_down", "bgp_address_family_not_activated"],
                "inject": {
                    "link_down": {"host_name": "leaf1", "intf_name": "eth1"},
                    "bgp_address_family_not_activated": {"host_name": "leaf1"},
                },
            }
        )
