"""Published releases retain their task failures, ground truth, and ontology."""

from __future__ import annotations

import pytest

from nika.problems.compat import PUBLISHED_RELEASES
from nika.problems.compat.routing import published_fault_ontology
from nika.problems.rca.materialize import (
    assert_root_causes_match,
    ground_truth_for_case,
)
from nika.workflows.agent.submission import fault_candidates
from nika.workflows.benchmark.load_config import read_benchmark_document
from nika.workflows.benchmark.migrate import materialize_case
from nika.workflows.benchmark.release import load_release

pytestmark = pytest.mark.contract


@pytest.mark.parametrize("version", sorted(PUBLISHED_RELEASES))
@pytest.mark.parametrize("split", ["dev", "test"])
def test_published_task_identity_and_ontology(version, split):
    release = load_release(version, split=split)
    raw_rows = read_benchmark_document(release.cases_path)["cases"]
    for raw, row in zip(raw_rows, release.cases, strict=True):
        assert row["problem"] == raw["problem"]
        if row["problem"] == "frr_service_down":
            truth = ground_truth_for_case(
                problem=row["problem"],
                params=row["inject"],
                scenario=row["scenario"],
                topo_size=row.get("topo_size") or "",
                release=version,
            )
            assert_root_causes_match(truth, row["root_causes"])
    ontology = {
        entry["id"]: entry["description"]
        for entry in published_fault_ontology(fault_candidates(version))
    }
    assert ontology["frr_service_down"] == "FRR routing daemon is unavailable."
    assert "routing_service_down" not in ontology


@pytest.mark.parametrize("version", ["0.2.0", "0.2.1"])
@pytest.mark.parametrize("split", ["dev", "test"])
def test_0_2_rows_recompute_their_ground_truth(version, split):
    env_cache: dict = {}
    for row in load_release(version, split=split).cases:
        truth = materialize_case(row, env_cache=env_cache, release=version)
        assert_root_causes_match(
            {"root_causes": truth["root_causes"]}, row["root_causes"]
        )


def test_published_legacy_releases_keep_published_environment_classes():
    from nika.net_env.compat import release_environment_class
    from nika.net_env.compat.published_clos import DCClos
    from nika.net_env.compat.published_fabric import P4DcFabric, SDNL3Clos

    sentinel = object()
    expected = {
        "dc_clos": DCClos,
        "sdn_l3_clos": SDNL3Clos,
        "p4_dc_fabric": P4DcFabric,
    }
    for version in ("0.1.0", "0.2.0", "0.2.1"):
        for scenario, cls in expected.items():
            assert release_environment_class(scenario, version, sentinel) is cls
        assert release_environment_class("campus_lan", version, sentinel) is sentinel

    for version in (None, "0.3.0"):
        for scenario in expected:
            assert release_environment_class(scenario, version, sentinel) is sentinel


def test_current_routing_service_candidates():
    names = fault_candidates(None)
    assert "routing_service_down" in names
    assert "frr_service_down" not in names
