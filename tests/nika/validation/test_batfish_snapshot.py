from __future__ import annotations

import json

import pytest

from nika.net_env.isp.kathara.lab import Isp
from nika.topology.catalog import SNDLIB_TOPOLOGY_NAMES
from nika.validation.batfish.snapshot import build_plan_snapshot

pytestmark = pytest.mark.unit


def _environment(topology: str = "abilene") -> Isp:
    return Isp(topo=topology, igp="ospf", bgp_mode="none", lab_name="snapshot-test")


def _snapshot(env: Isp, root):
    return build_plan_snapshot(
        root=root,
        contract=env.validation_contract,
        plan=env.plan,
        traffic=env.traffic,
        deployment_configs=env.deployment_configs,
    )


def test_snapshot_identity_and_deployment_data(tmp_path, subtests) -> None:
    env = _environment("abilene")
    snapshot = _snapshot(env, tmp_path / "one")
    with subtests.test(msg="deployment files and metadata"):
        _assert_deployment_data(env, snapshot)
    with subtests.test(msg="stable ID across directories"):
        assert _snapshot(env, tmp_path / "two").snapshot_id == snapshot.snapshot_id
    other = _snapshot(_environment("polska"), tmp_path / "other")
    assert other.snapshot_id != snapshot.snapshot_id


def _assert_deployment_data(env, snapshot):
    for device, deployed in env.deployment_configs.items():
        snapshot_config = (snapshot.path / "configs" / f"{device}.cfg").read_text()
        assert snapshot_config.endswith(deployed)
    assert snapshot.snapshot_id == env.validation_contract.contract_id
    assert snapshot.metadata == {
        "contract_id": env.validation_contract.contract_id,
        "topology": env.plan.topology_name,
        "router_count": len(env.plan.nodes),
        "host_count": len(env.traffic.hosts),
        "layer1_edge_count": len(env.plan.links) + len(env.traffic.edge_links),
        "snapshot_config_format": "CUMULUS_CONCATENATED",
    }
    host = env.traffic.hosts[0]
    host_model = json.loads(
        (snapshot.path / "hosts" / f"{host.host_name}.json").read_text()
    )
    assert host_model["hostInterfaces"][host.host_iface]["gateway"] == host.gateway
    layer1 = json.loads(
        (snapshot.path / "batfish" / "layer1_topology.json").read_text()
    )
    assert len(layer1["edges"]) == len(env.plan.links) + len(env.traffic.edge_links)


def test_analysis_normalizes_passive_interfaces_without_rewriting_evidence(tmp_path):
    from nika.validation.batfish.snapshot import analysis_input

    snapshot = _snapshot(_environment(), tmp_path)
    raw = {
        file.name: file.read_bytes()
        for file in (snapshot.path / "configs").glob("*.cfg")
    }
    assert any(b"ip ospf passive" in content for content in raw.values())
    with analysis_input(snapshot) as candidate:
        for name, original in raw.items():
            config = (candidate / "configs" / name).read_bytes()
            if b"ip ospf passive" in original:
                assert b" passive-interface " in config
            assert b"ip ospf passive" not in config
    assert not candidate.exists()
    assert {
        file.name: file.read_bytes()
        for file in (snapshot.path / "configs").glob("*.cfg")
    } == raw


def test_all_isp_catalog_topologies_have_unique_deterministic_intents() -> None:
    for topology in sorted(SNDLIB_TOPOLOGY_NAMES):
        first = _environment(topology).validation_contract
        second = _environment(topology).validation_contract
        assert first.to_json() == second.to_json()
        assert len({intent.id for intent in first.intents}) == len(first.intents)
