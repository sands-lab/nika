from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from nika.net_env.frr_validation import verify_frr_contract
from nika.net_env.isp.bgp import compile_bgp_plan
from nika.net_env.isp.contract import build_isp_validation_contract
from nika.net_env.isp.kathara.verify import _rpki_rtr_ok, verify_isp_lab
from nika.net_env.isp.traffic_stubs import attach_traffic_stubs
from nika.net_env.net_env_pool import (
    get_net_env_instance,
    resolve_scenario_backend,
    scenario_supported_backends,
)
from nika.net_env.routing.igp.ifaces import srl_ethernet_name
from nika.platforms.srlinux.common import srl_e1_name
from nika.traffic.matrix.models import TrafficInterval, TrafficMatrixSeries
from tests.support.net_env import stub_verify_collection  # noqa: F401

pytestmark = pytest.mark.usefixtures("stub_verify_collection")


@pytest.fixture
def intent_plan(synthetic_isp_plan):
    return synthetic_isp_plan(
        nodes=("D", "C", "B", "A"),
        links=(("A", "B"), ("B", "D"), ("B", "C")),
        name="intent-test",
        igp="ospf",
    )


def _traffic(plan):
    series = TrafficMatrixSeries(
        topology=plan.topology_name,
        source="demands",
        intervals=(TrafficInterval(index=0, duration_sec=5, flows=()),),
    )
    return attach_traffic_stubs(
        plan, series, pop_node_ids=tuple(node.node_id for node in plan.nodes)
    )


@pytest.mark.contract
def test_ospf_contract_covers_v1_properties_and_is_deterministic(intent_plan) -> None:
    original = intent_plan
    traffic = _traffic(original)
    first = build_isp_validation_contract(traffic.plan, traffic=traffic)
    second = build_isp_validation_contract(traffic.plan, traffic=traffic)
    assert first.to_json() == second.to_json()
    serialized = first.to_json().lower()
    assert all(
        token not in serialized
        for token in ("batfish", "ping", "curl", "vtysh", "shell", "command")
    )
    assert {intent.property for intent in first.intents} == {
        "reachability",
        "isolation",
        "waypoint",
        "adjacency",
    }
    assert sum(intent.property == "adjacency" for intent in first.intents) == 3
    waypoint = next(intent for intent in first.intents if intent.property == "waypoint")
    assert waypoint.level == "optional"
    assert waypoint.path is not None
    assert waypoint.path.must_avoid == ("c",)
    isolation = next(
        intent for intent in first.intents if intent.property == "isolation"
    )
    assert isolation.destination is not None
    assert isolation.destination.address == "192.0.2.0/24"
    assert first.design_source["denied_external_prefixes"] == ["192.0.2.0/24"]


@pytest.mark.contract
def test_bgp_contract_uses_bgp_plan_sessions_and_prefix_expectations(
    intent_plan,
) -> None:
    original = intent_plan
    traffic = _traffic(original)
    bgp = compile_bgp_plan(traffic.plan, "ibgp_rr")
    assert bgp is not None
    contract = build_isp_validation_contract(
        traffic.plan, traffic=traffic, bgp_plan=bgp
    )
    bgp_adjacencies = [
        intent
        for intent in contract.intents
        if intent.property == "adjacency"
        and intent.adjacency is not None
        and intent.adjacency.protocol == "bgp"
    ]
    assert len(bgp_adjacencies) == len(bgp.sessions)
    bgp_reachability = [
        intent for intent in contract.intents if intent.id.startswith("reach.bgp.")
    ]
    assert len(bgp_reachability) == len(bgp.expect_reachable)
    assert all(intent.destination.kind == "prefix" for intent in bgp_reachability)


class _ContractRuntime:
    def __init__(self, outputs: dict[tuple[str, str], str]):
        self.outputs = outputs

    def exec(self, host: str, command: str, timeout: float = 10.0) -> str:
        return self.outputs.get((host, command), "")


@pytest.mark.contract
@pytest.mark.parametrize("level", ["required", "optional"])
def test_unsupported_entity_retains_other_intent_evidence(intent_plan, level) -> None:
    from nika.net_env.frr_validation import intent_command

    traffic = _traffic(intent_plan)
    contract = build_isp_validation_contract(traffic.plan, traffic=traffic)
    valid = next(
        intent for intent in contract.intents if intent.property == "reachability"
    )
    invalid = valid.model_copy(
        update={
            "id": "reach.unsupported",
            "level": level,
            "destination": valid.destination.model_copy(update={"address": None}),
        }
    )
    missing_node = valid.model_copy(
        update={
            "id": "reach.missing-node",
            "level": level,
            "source": valid.source.model_copy(update={"kind": "service", "node": ""}),
        }
    )
    contract = contract.model_copy(update={"intents": (invalid, missing_node, valid)})
    request = intent_command(valid)
    runtime = _ContractRuntime(
        {
            (
                request.node,
                request.command,
            ): "1 packets transmitted, 1 received, 0% packet loss"
        }
    )
    report = verify_frr_contract(runtime, contract=contract, plan=traffic.plan)
    results = {result.intent: result for result in report.results}
    assert results[invalid.id].status == results[missing_node.id].status == "error"
    assert "cannot be used as a runtime source" in results[missing_node.id].reason
    assert results[valid.id].status == "passed"
    assert (report.status == "passed") is (level == "optional")


@pytest.mark.contract
def test_runtime_verifier_reports_per_intent_evidence(intent_plan) -> None:
    original = intent_plan
    traffic = _traffic(original)
    contract = build_isp_validation_contract(traffic.plan, traffic=traffic)
    outputs: dict[tuple[str, str], str] = {}
    for intent in contract.intents:
        if intent.property == "adjacency":
            assert intent.adjacency is not None
            adjacency = intent.adjacency
            key = (adjacency.local_node, "vtysh -c 'show ip ospf neighbor'")
            outputs[key] = outputs.get(key, "") + (
                f"{adjacency.remote_router_id} 1 Full/DR 00:00:30 {adjacency.remote_address} eth0\n"
            )
        elif intent.property == "reachability":
            assert intent.source is not None and intent.destination is not None
            outputs[
                (
                    intent.source.name,
                    f"ping -I {intent.source.address} -c 1 -W 2 {intent.destination.address}",
                )
            ] = "1 packets transmitted, 1 packets received, 0% packet loss"
    from nika.net_env.frr_validation import intent_command

    for intent in contract.intents:
        if intent.property == "isolation":
            command = intent_command(intent)
            outputs[command.node, command.command] = (
                "1 packets transmitted, 0 received, 100% packet loss"
            )
    report = verify_frr_contract(
        _ContractRuntime(outputs), contract=contract, plan=traffic.plan
    )
    assert report.status == "passed"
    assert len(report.results) == len(contract.intents)
    required = {intent.id for intent in contract.intents if intent.level == "required"}
    assert all(
        result.status == "passed"
        for result in report.results
        if result.intent in required
    )
    assert all(result.evidence for result in report.results)
    adjacency_result = next(
        result
        for result in report.results
        if next(
            intent for intent in contract.intents if intent.id == result.intent
        ).property
        == "adjacency"
    )
    assert adjacency_result.evidence["command"] == ("vtysh -c 'show ip ospf neighbor'")
    assert "Full/DR" in adjacency_result.evidence["output"]
    reachability_result = next(
        result
        for result in report.results
        if next(
            intent for intent in contract.intents if intent.id == result.intent
        ).property
        == "reachability"
    )
    checked = next(
        intent for intent in contract.intents if intent.id == reachability_result.intent
    )
    assert reachability_result.evidence["command"] == (
        f"ping -I {checked.source.address} -c 1 -W 2 {checked.destination.address}"
    )
    assert (
        reachability_result.evidence["output"]
        == "1 packets transmitted, 1 packets received, 0% packet loss"
    )


@pytest.mark.unit
def test_isp_backend_resolution() -> None:
    assert scenario_supported_backends("isp_abilene") == ["kathara", "containerlab"]
    assert (
        resolve_scenario_backend("isp_abilene", default_when_ambiguous="kathara")
        == "kathara"
    )
    with pytest.raises(ValueError, match="--backend"):
        resolve_scenario_backend("isp_abilene")


@pytest.mark.unit
def test_clab_rejects_kathara_only_rpki_mode() -> None:
    with pytest.raises(ValueError, match="backend"):
        get_net_env_instance(
            "isp_abilene_ebgp_rpki",
            backend="containerlab",
            device_profile="nokia_srlinux",
        )


@pytest.mark.unit
def test_iface_mapping() -> None:
    assert srl_e1_name("eth0") == "e1-1"
    assert srl_ethernet_name("eth0") == "ethernet-1/1"


class _FakeRuntime:
    def __init__(self, *, nodes: set[str] | None = None, overrides: dict | None = None):
        self.nodes = nodes or set()
        self.overrides = overrides or {}

    def list_nodes(self) -> list[str]:
        return sorted(self.nodes)

    def exec(self, host: str, command: str, timeout: float = 10.0) -> str:
        return self.overrides.get((host, command), "1 packets received")


@pytest.mark.unit
def test_verify_success_isis(synthetic_isp_plan) -> None:
    plan = synthetic_isp_plan(igp="isis")
    devices = {n.device_name for n in plan.nodes}
    healthy: dict[tuple[str, str], str] = {}
    for node in plan.nodes:
        device = node.device_name
        healthy[(device, "systemctl is-active frr")] = "active\n"
        healthy[(device, "ip -4 -o addr show dev lo")] = (
            f"1: lo    inet {node.loopback} scope global lo"
        )
        neighbors = ["Area 1:", " System Id  Interface  L  State  Holdtime  SNPA"]
        for iface in node.interfaces:
            healthy[(device, f"ip -4 -o addr show dev {iface.name}")] = (
                f"2: {iface.name}    inet {iface.address} scope global {iface.name}"
            )
            neighbors.append(
                f" {iface.peer_device}  {iface.name}  2  Up  28  2020.2020.2020"
            )
        healthy[(device, "vtysh -c 'show isis neighbor'")] = "\n".join(neighbors)

    for node in plan.nodes:
        healthy[node.device_name, "systemctl is-active frr"] = "active"
        healthy[node.device_name, "ip -j -4 addr show"] = json.dumps(
            [
                {
                    "ifname": "lo",
                    "addr_info": [{"family": "inet", "local": node.loopback}],
                },
                *[
                    {
                        "ifname": interface.name,
                        "addr_info": [{"family": "inet", "local": interface.address}],
                    }
                    for interface in node.interfaces
                ],
            ]
        )
        routes = [{"dst": node.loopback, "type": "local", "table": "local"}]
        for interface in node.interfaces:
            peer = next(
                other
                for other in plan.nodes
                if other.device_name == interface.peer_device
            )
            routes.append(
                {
                    "dst": peer.loopback,
                    "gateway": interface.peer_address,
                    "dev": interface.name,
                }
            )
        healthy[node.device_name, "ip -j -4 route show table all"] = json.dumps(routes)

    result = verify_isp_lab(
        _FakeRuntime(nodes=devices, overrides=healthy),
        plan=plan,
        scenario_name="isp_abilene",
    )
    assert result["verified"], result["checks"]

    down = dict(healthy)
    down[("a", "vtysh -c 'show isis neighbor'")] = healthy[
        ("a", "vtysh -c 'show isis neighbor'")
    ].replace(" Up ", " Initializing ")
    result = verify_isp_lab(
        _FakeRuntime(nodes=devices, overrides=down),
        plan=plan,
        scenario_name="isp_abilene",
    )
    assert not result["verified"]
    assert result["checks"]["igp_adjacencies"] is False


@pytest.mark.unit
@pytest.mark.parametrize(
    ("output", "connected"),
    [
        ("rpki tcp cache 192.0.2.9 3323 pref 1 (connected)", True),
        # The configured cache is listed even while it is unreachable.
        ("rpki tcp cache 192.0.2.9 3323 pref 1", False),
        ("No connection to RPKI cache server.", False),
    ],
)
def test_rpki_health_needs_an_established_cache_session(output, connected) -> None:
    runtime = SimpleNamespace(exec=lambda *_args, **_kwargs: output)
    plan = SimpleNamespace(
        inventory={"rov_observer": "r1", "rpki_rtr": {"address": "192.0.2.9"}}
    )
    assert _rpki_rtr_ok(runtime, plan) is connected
