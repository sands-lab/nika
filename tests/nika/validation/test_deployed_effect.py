"""Replay FRR fault edits against the stored ISP deployments."""

import json
import re
import time
from types import SimpleNamespace

import pytest

from nika.failures.rca.inventory import load_offline_net_env
from nika.failures.routing_control_plane.ospf_duplicate_router_id import (
    OSPFDuplicateRouterId,
)
from nika.failures.routing_control_plane.ospf_neighbor import OSPFNeighborMissing
from nika.validation.batfish.client import _check_ospf_router_ids
from nika.validation.effect import build_failure_effect_contract

pytestmark = pytest.mark.contract


def _failure(cls, env, host, **injection):
    """An injected failure as the effect check sees it after inject."""
    failure = cls.__new__(cls)
    failure.net_env = env
    failure._resolved_params = SimpleNamespace(host_name=host)
    for name, value in injection.items():
        setattr(failure, name, value)
    return failure


def _snapshot(env, host, config, tmp_path, failure=None):
    def read(node, command):
        assert command == "cat /etc/frr/frr.conf"
        return config if node == host else env.deployment_configs[node]

    return env.batfish_snapshot(
        env.get_validation_contract(),
        tmp_path / "failure-effect",
        runtime=SimpleNamespace(exec=read),
        expectations=failure.effect_snapshot_expectations() if failure else None,
    )


@pytest.mark.parametrize("topology,host", [("cost266", "prague"), ("pioro40", "n9")])
def test_deployed_isis_projection_preserves_bgp_changes(topology, host, tmp_path):
    env = load_offline_net_env(f"isp_{topology}", igp="isis", bgp_mode="ibgp_rr")
    original = env.deployment_configs[host]
    changed = (
        original.replace("router bgp 65000", "router bgp 65600")
        if host == "prague"
        else re.sub(r" +network 203\.0\.115\.0/24\n", "", original)
    )
    assert changed != original
    snapshot = _snapshot(env, host, changed, tmp_path)
    config = (snapshot.path / "configs" / f"{host}.cfg").read_text()
    assert "router isis CORE" in config
    assert snapshot.metadata["snapshot_config_format"] == "CISCO_IOS_XR"
    if host == "prague":
        assert "router bgp 65600" in config and "remote-as 65000" in config
    else:
        assert "network 203.0.115.0/24" not in config
        assert "ipv4 address 203.0.115.1/24" in config
    edges = json.loads((snapshot.path / "batfish/layer1_topology.json").read_text())[
        "edges"
    ]
    for edge in edges:
        for endpoint in edge.values():
            if endpoint["hostname"] == host:
                assert endpoint["interfaceName"].startswith("GigabitEthernet")
                assert endpoint["interfaceName"] in config


def test_deployed_ospf_passive_keeps_changed_area(tmp_path):
    env = load_offline_net_env("isp_germany50", igp="ospf", bgp_mode="none")
    changed = env.deployment_configs["ulm"].replace(
        "ip ospf area 0.0.0.0", "ip ospf area 66"
    )
    snapshot = _snapshot(env, "ulm", changed, tmp_path)
    for path in (snapshot.path / "configs").glob("*.cfg"):
        config = path.read_text()
        assert "ip ospf passive" not in config
        assert " passive-interface " in config
        assert ("ip ospf area 66" in config) == (path.stem == "ulm")


@pytest.mark.parametrize(
    "injection",
    [
        {"_dropped_binding": ("interface", "eth0", "0.0.0.0")},
        {"_dropped_binding": ("network", "10.0.0.12/31", "0.0.0.0")},
    ],
)
def test_removed_binding_requires_one_loss_and_six_preserved(injection):
    env = load_offline_net_env("isp_dfn-bwin_ebgp_rtbh")
    problem = _failure(OSPFNeighborMissing, env, "muenchen", **injection)
    effect = build_failure_effect_contract(problem, env.get_validation_contract())
    assert [e.intent for e in effect.expected_change] == [
        "adj.ospf.berlin.muenchen.10-0-0-12"
    ]
    assert len(effect.must_preserve) == 6
    problem._dropped_binding = ("network", "10.0.0.0/8", "0")
    with pytest.raises(ValueError, match="exactly one"):
        build_failure_effect_contract(problem, env.get_validation_contract())


def test_only_injected_ospf_collision_is_required(tmp_path):
    env = load_offline_net_env("isp_dfn-bwin", igp="ospf", bgp_mode="none")
    problem = _failure(OSPFDuplicateRouterId, env, "berlin", _twin_host="frankfurt")
    effect = build_failure_effect_contract(problem, env.get_validation_contract())
    assert [e.intent for e in effect.expected_change] == [
        "adj.ospf.berlin.frankfurt.10-0-0-0"
    ]
    assert len(effect.must_preserve) == 8
    changed = env.deployment_configs["berlin"].replace(
        "ospf router-id 10.255.0.1", "ospf router-id 10.255.0.2"
    )
    snapshot = _snapshot(env, "berlin", changed, tmp_path, problem)
    ids = snapshot.metadata["expected_ospf_router_ids"]
    rows = [
        dict(
            Node=n.device_name,
            VRF="default",
            Process_ID="default",
            Router_ID=n.router_id,
        )
        for n in env.plan.nodes
    ]

    def check():
        return _check_ospf_router_ids(rows, ids, time.monotonic()).status

    assert check() == "failed"
    berlin = next(r for r in rows if r["Node"] == "berlin")
    berlin["Router_ID"] = "10.255.0.3"
    assert check() == "failed"
    berlin["Router_ID"] = "10.255.0.2"
    assert check() == "passed"
    rows.append(berlin)
    assert check() == "failed"


def test_nonadjacent_collision_requires_router_ids_and_preserved_sessions(
    monkeypatch, tmp_path
):
    from nika.net_env.contract import (
        ValidationReport,
        ValidationResult,
        ValidationSanityResult,
    )
    from nika.validation import effect
    from scripts.release_admission.live import _deployed_effect_stage

    env = load_offline_net_env("isp_newyork", igp="ospf", bgp_mode="none")
    problem = _failure(OSPFDuplicateRouterId, env, "n4", _twin_host="n1")
    contract = build_failure_effect_contract(problem, env.get_validation_contract())
    assert not contract.expected_change and len(contract.must_preserve) == 6

    def stage(check, status="passed", adjacency="passed"):
        def report(problem, scoped, root):
            return ValidationReport.from_results(
                scoped,
                "batfish",
                [
                    ValidationResult(
                        intent=i.id, verifier="batfish", status=adjacency, duration_ms=1
                    )
                    for i in scoped.intents
                ],
                sanity=[
                    ValidationSanityResult(check=check, status=status, duration_ms=1)
                ],
            )

        monkeypatch.setattr(effect, "_faulty_batfish_report", report)
        return _deployed_effect_stage(problem, tmp_path).status

    assert stage("configuration_parse") == "no_evidence"
    assert stage("ospf_router_ids", "failed") == "fail"
    assert stage("ospf_router_ids", adjacency="failed") == "fail"
    assert stage("ospf_router_ids") == "pass"
