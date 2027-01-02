from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from nika.config import BENCHMARK_DIR
from nika.failures.rca.inventory import load_offline_net_env
from nika.failures.rca.materialize import ground_truth_for_case
from nika.failures.registry import get_failure_class
from nika.failures.support.benchmark_targets import workload_exercises
from nika.incident import HEALTHY_FAILURE
from nika.release.candidate_context import deployment_environment_key
from nika.release.load_config import load_candidate_catalog
from nika.workflows.benchmark.inject_enumerate import enumerate_inject_params
from nika.workflows.benchmark.inject_resolve import validate_benchmark_case

pytestmark = pytest.mark.contract


def _write_catalog(pool: Path, *, host="client_1_1") -> None:
    candidate = pool / "dc_clos" / "link_down.yaml"
    candidate.parent.mkdir()
    case = {
        "topo_size": "s",
        "inject": {"host_name": host, "intf_name": "eth0"},
        "root_causes": [
            {
                "resource": {"kind": "link", "name": "client_1_1:eth0--leaf_1:eth1"},
                "fault_type": "link_down",
            }
        ],
    }
    candidate.write_text(
        yaml.safe_dump(
            {
                "scenario": {"name": "dc_clos"},
                "failure": {"fault_type": "link_down", "cases": [case]},
            }
        ),
        encoding="utf-8",
    )


def test_candidate_catalog_loads_flat_case(tmp_path: Path) -> None:
    _write_catalog(tmp_path)
    (row,) = load_candidate_catalog(tmp_path, env="dc_clos", failure="link_down")
    assert row["candidate_option_id"] == (
        "scenario=dc_clos__topo_size=s__problem=link_down"
        "__inject.host_name=client_1_1__inject.intf_name=eth0"
    )
    assert row["inject"] == {"host_name": "client_1_1", "intf_name": "eth0"}
    assert row["root_causes"] == [
        {
            "resource": {"kind": "link", "name": "client_1_1:eth0--leaf_1:eth1"},
            "fault_type": "link_down",
        }
    ]


@pytest.mark.parametrize(
    "host", [["pc"], {"name": "pc"}, {"pc"}], ids=["list", "mapping", "set"]
)
def test_candidate_catalog_rejects_compound_inject(tmp_path: Path, host) -> None:
    _write_catalog(tmp_path, host=host)
    with pytest.raises(ValueError, match="inject must use scalar values"):
        load_candidate_catalog(tmp_path)


def test_catalog_reports_first_error_in_file_order(tmp_path, monkeypatch):
    """An earlier cross-file duplicate takes precedence over a later invalid file."""
    from nika.release import load_config

    monkeypatch.setattr(load_config, "_PARALLEL_CATALOG_BYTES", 0)
    healthy = "scenario: {name: dc_clos}\nhealthy: {variants: [{topo_size: s}]}\n"
    (tmp_path / "c.yaml").write_text("invalid")
    (tmp_path / "b.yaml").write_text(healthy)
    (tmp_path / "a.yaml").write_text(healthy)
    with pytest.raises(ValueError, match="Duplicate candidate option_id"):
        load_candidate_catalog(tmp_path)


def test_catalog_rejects_links_outside_the_pool(tmp_path):
    pool = tmp_path / "pool"
    pool.mkdir()
    (pool / "alias.yaml").symlink_to(tmp_path / "other.yaml")
    with pytest.raises(ValueError, match="escapes pool directory"):
        load_candidate_catalog(pool)


def test_link_down_enumerates_distinct_topology_links() -> None:
    net_env = load_offline_net_env("dc_clos", "s")
    options = enumerate_inject_params("link_down", "dc_clos", "s", net_env=net_env)
    targets = {(row["host_name"], row["intf_name"]) for row in options}
    assert len(targets) > 1
    resources = set()
    for inject in options:
        validate_benchmark_case("dc_clos", "link_down", inject, "s", net_env=net_env)
        truth = ground_truth_for_case(
            failure="link_down",
            params=inject,
            scenario="dc_clos",
            topo_size="s",
            net_env=net_env,
        )
        resources.add(truth.root_causes[0].resource.id)
    assert len(resources) == len(options)
    assert "link/leaf_1:eth3--spine_1:eth0" in resources


def test_isp_link_variants_recompute_symptom_targets() -> None:
    net_env = load_offline_net_env(
        "isp_janos-us", igp="isis", bgp_mode="none", rpki=False
    )
    options = enumerate_inject_params(
        "link_packet_corruption",
        "isp_janos-us",
        "m",
        deploy_options={"igp": "isis", "bgp_mode": "none", "rpki": "false"},
        net_env=net_env,
    )
    assert len(options) > 1
    symptoms = {(row["symptom_host"], row["peer_host"]) for row in options}
    assert len(symptoms) > 1
    albany = next(
        row
        for row in options
        if row["host_name"] == "albany" and row["intf_name"] == "eth0"
    )
    assert albany["symptom_host"] == "pc_albany"
    assert albany["peer_host"] == "pc_cleveland"
    assert albany["probe_dst_ip"].startswith("10.254.")


def test_link_family_failures_share_inject_targets() -> None:
    net_env = load_offline_net_env("campus_lan", "s")
    baseline = enumerate_inject_params("link_down", "campus_lan", "s", net_env=net_env)
    baseline_targets = {(row["host_name"], row["intf_name"]) for row in baseline}
    assert len(baseline_targets) > 1
    assert ("backend_web_0", "eth0") in baseline_targets

    detach = enumerate_inject_params("link_detach", "campus_lan", "s", net_env=net_env)
    detach_targets = {(row["host_name"], row["intf_name"]) for row in detach}
    assert detach_targets < baseline_targets
    assert ("backend_web_0", "eth0") not in detach_targets
    assert ("pc_1_1_1_1", "eth0") in detach_targets

    for failure in (
        "link_flap",
        "link_packet_corruption",
    ):
        options = enumerate_inject_params(failure, "campus_lan", "s", net_env=net_env)
        targets = {(row["host_name"], row["intf_name"]) for row in options}
        # Host-side link faults require exactly two endpoints.
        assert targets < baseline_targets
        assert ("backend_web_0", "eth0") not in targets
        assert len(targets) > 1
        for inject in options:
            validate_benchmark_case("campus_lan", failure, inject, "s", net_env=net_env)

    # link_capacity_bottleneck needs the scenario's bulk transit traffic to load
    # the shaped link: campus_lan declares a workload without it, so it offers
    # no target there, and where it does offer targets all are exercised ones.
    assert not enumerate_inject_params(
        "link_capacity_bottleneck", "campus_lan", "s", net_env=net_env
    )
    clos = load_offline_net_env("min3clos", "s")
    capacity = enumerate_inject_params(
        "link_capacity_bottleneck", "min3clos", "s", net_env=clos
    )
    assert capacity
    capacity_cls = get_failure_class("link_capacity_bottleneck")
    for inject in capacity:
        assert workload_exercises(capacity_cls, clos, inject)
        validate_benchmark_case(
            "min3clos", "link_capacity_bottleneck", inject, "s", net_env=clos
        )


def test_bundled_candidate_catalog_loads_all_options(bundled_candidates) -> None:
    pool = BENCHMARK_DIR / "working" / "pool"
    assert pool.is_dir()
    candidate_files = sorted(pool.rglob("*.yaml"))
    assert candidate_files
    retired = {"isp", "isp_ebgp_rtbh", "iosxr_simple_bgp"}
    assert not any((pool / name).is_dir() for name in retired)
    assert not any("iosxr_simple_bgp" in path.as_posix() for path in candidate_files)
    failure_text = next(
        path for path in candidate_files if path.name == "link_down.yaml"
    ).read_text(encoding="utf-8")
    assert "case_type:" not in failure_text
    assert "catalog_version:" not in failure_text
    assert "option_id:" not in failure_text
    assert "fault_type: link_down" in failure_text
    assert "cases:" in failure_text
    assert "variants:" not in failure_text
    assert "resources:" not in failure_text
    rows = bundled_candidates
    assert rows
    assert retired.isdisjoint(row["scenario"] for row in rows)
    assert len({row["candidate_option_id"] for row in rows}) == len(rows)
    healthy = [row for row in rows if row["failure"] == HEALTHY_FAILURE]
    assert {
        "campus_lan",
        "dc_clos",
        "enterprise_branch",
        "isp_abilene",
        "isp_abilene_ebgp_rtbh",
        "isp_abilene_ebgp_rpki",
        "k8s_lab",
        "llmd_lab",
        "min3clos",
        "p4_dc_fabric",
        "p4_dc_gateway",
        "sdn_l3_clos",
    } <= {row["scenario"] for row in healthy}
    assert all(row["inject"] == {} and row["root_causes"] == [] for row in healthy)
    healthy_environments = {deployment_environment_key(row) for row in healthy}
    assert all(
        deployment_environment_key(row) in healthy_environments
        for row in rows
        if row["failure"] != HEALTHY_FAILURE
    )


def test_failure_parameters_keep_every_declared_key(bundled_candidates) -> None:
    """Pydantic drops unknown keys, so a probe could silently use other endpoints."""
    from nika.failures.registry import get_failure_class

    dropped = {
        (row["failure"], key)
        for row in bundled_candidates
        if row["failure"] != HEALTHY_FAILURE
        for key in row["inject"]
        if key not in get_failure_class(row["failure"]).Params.model_fields
    }
    assert not dropped
