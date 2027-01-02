"""Contracts for the P4 gateway benchmark scenario."""

from __future__ import annotations

import ipaddress
import json
from types import SimpleNamespace

import pytest

from nika.net_env.net_env_pool import list_all_net_envs
from nika.net_env.p4_dc_gateway.control import build_gateway_intent
from nika.net_env.p4_dc_gateway.fault_writes import ternary_miss_row
from nika.net_env.p4_dc_gateway.topology_model import (
    CLIENT_ACCESS_MTU,
    CONN_TABLE_CAPACITY,
    SIZE_TABLE,
    VIP_IP,
    VIP_PORT,
    build_gateway_fabric_model,
)
from nika.net_env.p4_dc_gateway.verify import (
    _collector_telemetry,
    _p4runtime_consistent,
    int_probe_command,
)
from nika.service.kathara.telemetry_api import KatharaTelemetryAPI
from nika.traffic.burst import build_burst_flows, flow_id_for_five_tuple
from nika.workflows.benchmark.inject_resolve import resolve_inject_params
from tests.support.net_env import stub_verify_collection  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("stub_verify_collection")]


@pytest.mark.parametrize("size", ["s", "m", "l"])
def test_gateway_inventory_and_full_mesh(size: str) -> None:
    model = build_gateway_fabric_model(size)  # type: ignore[arg-type]
    dimensions = (
        model.gateway_count,
        model.spine_count,
        model.leaf_count,
        model.client_count,
        model.service_count,
    )
    assert dimensions == SIZE_TABLE[size]
    assert len(model.gateway_spine_links) == model.gateway_count * model.spine_count
    assert len(model.spine_leaf_links) == model.spine_count * model.leaf_count
    assert all(len(model.services_on_leaf(leaf)) == 2 for leaf in model.leaves)
    assert all(model.client_on_gateway(gateway) for gateway in model.gateways)


def test_gateway_intent_has_roles_ecmp_telemetry_and_ecn() -> None:
    model = build_gateway_fabric_model("s")
    intent = build_gateway_intent(model)
    assert intent["pipeline"]["ecmp_hash"] == "5-tuple"
    for name, switch in intent["switches"].items():
        assert switch["role"] == model.switch_info[name].role
        assert switch["ecn"]
        assert switch["telemetry_ip"].startswith("172.29.0.")
        assert switch["members"] and switch["groups"] and switch["ipv4_lpm"]
    assert all(
        len(group["member_ids"]) == model.spine_count
        for gateway in model.gateways
        for group in intent["switches"][gateway]["groups"]
        if group["kind"] == "service_ecmp"
    )
    lb = intent["l4_load_balancer"]
    assert lb["vip"] == {"ip": VIP_IP, "port": VIP_PORT, "protocol": "tcp"}
    assert lb["conn_table"]["capacity"] == CONN_TABLE_CAPACITY
    assert len(lb["backends"]) == 2
    assert all(
        "l4_load_balancer" in intent["switches"][gateway] for gateway in model.gateways
    )


def test_public_registry_contains_gateway() -> None:
    public = list_all_net_envs()
    assert "p4_dc_gateway" in public


@pytest.mark.parametrize(
    "failure",
    [
        "silent_egress_packet_loss",
        "int_insufficient_mtu_headroom",
        "p4_ecn_threshold_misconfiguration",
        "p4_tcam_entry_corruption",
        "tcp_syn_flood_attack",
    ],
)
def test_gateway_inject_resolution_is_seed_stable(failure: str) -> None:
    first = resolve_inject_params(failure, "p4_dc_gateway", "s", seed=91)
    second = resolve_inject_params(failure, "p4_dc_gateway", "s", seed=91)
    assert first == second


def test_burst_flow_identity_is_seed_stable() -> None:
    first = build_burst_flows(["client_1", "client_2"], "service_1_1", "tcp", 7)
    second = build_burst_flows(["client_1", "client_2"], "service_1_1", "tcp", 7)
    assert first == second
    assert len({flow.flow_id for flow in first}) == 2
    assert len({flow.source_port for flow in first}) == 2


def test_burst_supports_deterministic_flow_fanout() -> None:
    flows = build_burst_flows(["client_1"], "service_1_1", "tcp", 7, 4)
    assert len(flows) == 4
    assert len({flow.source_port for flow in flows}) == 4


def test_burst_and_telemetry_share_five_tuple_flow_id() -> None:
    assert flow_id_for_five_tuple("192.0.2.10", "10.0.1.11", "tcp", 23456, 5201) == (
        "1367f06366f44e97"
    )


def test_telemetry_query_aligns_unix_second_event_times(monkeypatch) -> None:
    api = KatharaTelemetryAPI.__new__(KatharaTelemetryAPI)
    api.lab = SimpleNamespace(name="p4_dc_gateway_a1b2c3")
    row = {
        "packet_timestamp": 1_750_000_000_500_000_000,
        "flow_id": "flow-a",
        "hop_sequence": [],
    }

    def execute(host, command, **kwargs):
        assert host == "collector"
        assert "--page 1750000000000000000 1750000001000000000" in command
        assert "flow-a" in command
        return json.dumps(row)

    monkeypatch.setattr(api, "exec_cmd", execute)
    assert api.int_query_telemetry(
        "1750000000", end_time="1750000001", flow_id="flow-a"
    ) == [row]


@pytest.mark.parametrize(
    ("prefix", "target", "others", "row"),
    [
        # dev and test release rows: only the target loses its route.
        ("10.0.4.0/24", "10.0.4.11", ["10.0.4.12"], ("10.0.4.1", "255.255.255.1")),
        ("10.0.1.0/24", "10.0.1.12", ["10.0.1.11"], ("10.0.1.4", "255.255.255.4")),
    ],
)
def test_tcam_corruption_flips_one_mask_bit_that_spares_peers(
    prefix: str, target: str, others: list[str], row: tuple[str, str]
) -> None:
    assert ternary_miss_row(prefix, target, others) == row
    value, mask = (int(ipaddress.IPv4Address(item)) for item in row)
    hit = int(ipaddress.IPv4Address(target))
    assert hit & mask == value
    assert all(int(ipaddress.IPv4Address(ip)) & mask != value for ip in others)


def test_gateway_client_access_ports_have_lower_mtu() -> None:
    model = build_gateway_fabric_model("m")
    intent = build_gateway_intent(model)
    for gateway in model.gateways:
        port = model.port_to_peer(gateway, model.client_on_gateway(gateway).name)
        assert intent["switches"][gateway]["egress_mtu"] == {
            str(port.bmv2_port): CLIENT_ACCESS_MTU
        }
    assert all(
        "egress_mtu" not in intent["switches"][name]
        for name in model.spines + model.leaves
    )


def test_p4_mcp_servers_expose_only_live_interfaces() -> None:
    from nika.mcp.servers.kathara import bmv2_server, telemetry_server

    assert set(bmv2_server.mcp._tool_manager._tools) == {"p4rt_exec"}
    assert set(telemetry_server.mcp._tool_manager._tools) == {"int_query_telemetry"}


class _CollectorRuntime:
    def __init__(self, records: list[dict]) -> None:
        self.output = "\n".join(__import__("json").dumps(row) for row in records)

    def exec(self, _host: str, _command: str, timeout: float = 10.0) -> str:
        return self.output


def _hop(switch_id: int) -> dict:
    return {
        "switch_id": switch_id,
        "switch": f"switch_{switch_id}",
        "ingress_port": 1,
        "egress_port": 2,
        "hop_latency": 20,
        "queue_occupancy": 0,
        "sink": False,
    }


def test_collector_verification_requires_complete_expected_trace() -> None:
    model = build_gateway_fabric_model("s")
    ok, details = _collector_telemetry(_CollectorRuntime([]), model)
    assert not ok
    assert details["candidate_records"] == 0

    record = {
        "flow_id": "flow-1",
        "packet_id": "packet-1",
        "packet_timestamp": 123,
        "src": model.clients[0].ip,
        "dst": model.services[0].ip,
        "protocol": 6,
        "dst_port": 80,
        "m": 0,
        "e": 0,
        "trace_complete": True,
        "hop_sequence": [
            _hop(model.switch_info[model.gateways[0]].device_id),
            _hop(model.switch_info[model.spines[0]].device_id),
            _hop(model.switch_info[model.leaves[0]].device_id),
        ],
    }
    ok, details = _collector_telemetry(_CollectorRuntime([record]), model)
    assert ok
    assert details["roles_seen"] == {
        "gateway": True,
        "spine": True,
        "leaf": True,
    }

    record["hop_sequence"] = record["hop_sequence"][:2]
    ok, details = _collector_telemetry(_CollectorRuntime([record]), model)
    assert not ok
    assert not details["roles_seen"]["leaf"]


def test_int_probe_uses_service_address_instead_of_vip() -> None:
    model = build_gateway_fabric_model("s")

    request = int_probe_command(model)
    assert request.node == model.clients[0].name
    assert model.services[0].ip in request.command
    assert VIP_IP not in request.command


def test_gateway_p4runtime_verification_checks_programmed_state() -> None:
    model = build_gateway_fabric_model("s")
    live = {
        name: {
            "pipeline": {"ok": True},
            "mismatches": [],
            "ipv4_lpm": [{}],
            "groups": [{}],
            "members": [{}],
        }
        for name in model.fabric_switches()
    }
    ok, _details = _p4runtime_consistent({"ok": True, "switches": live}, model)
    assert ok

    live[model.gateways[0]]["mismatches"] = ["ipv4_lpm"]
    ok, _details = _p4runtime_consistent({"ok": True, "switches": live}, model)
    assert not ok


def test_int_pages_preserve_middle_evidence_within_tool_budget(monkeypatch):
    from nika.mcp.servers.kathara import telemetry_server as server

    records = [{"packet_id": str(i), "hop_sequence": ["x" * 300]} for i in range(100)]

    records[50]["hop_sequence"] = ["x" * 7000]

    class API:
        def __init__(self, **kwargs):
            pass

        def int_query_telemetry(self, **kwargs):
            stop = max(0, len(records) - kwargs["offset"])
            return records[max(0, stop - kwargs["limit"]) : stop]

    monkeypatch.setattr(server, "KatharaTelemetryAPI", API)
    monkeypatch.setattr(server, "get_lab_name", lambda: "test")
    seen = []
    offset = 0
    while True:
        page = server.int_query_telemetry("0", end_time="1", offset=offset)
        assert len(json.dumps(page, indent=2)) <= 7000
        if "error" in page:
            assert "next_offset" not in page
            assert page["trace"]["packet_id"] == "50"
            seen.append("50")
            offset = page["offset"] + 1
            continue
        seen.extend(row["packet_id"] for row in page["records"])
        if page["next_offset"] is None:
            break
        offset = page["next_offset"]
    assert len(seen) == len(set(seen)) == len(records)
    assert set(seen) == {row["packet_id"] for row in records}


@pytest.mark.parametrize(("size", "expected_workers"), [("s", 2), ("m", 4), ("l", 4)])
def test_gateway_fan_in_caps_workers_and_uses_frequent_bursts(
    size: str, expected_workers: int
) -> None:
    from nika.net_env.p4_dc_gateway.lab import STATUS_ANSWER_DATAGRAMS, P4DcGateway

    env = P4DcGateway(topo_size=size)  # type: ignore[arg-type]
    workload = env.business_workload()
    workers = [p for p in workload.processes if p.command == "site-agent"]
    collectors = [p for p in workload.processes if p.command == "status-collector"]
    assert len(workers) == expected_workers
    assert [p.node for p in workers] == [
        c.name for c in env.model.clients[:expected_workers]
    ]
    assert len(collectors) == 1
    args = collectors[0].args
    assert args[args.index("--period") + 1] == "1-2"
    assert args[args.index("--count") + 1] == str(STATUS_ANSWER_DATAGRAMS)


@pytest.mark.parametrize("size", ["s", "m", "l"])
def test_gateway_default_probe_icmp_avoids_fan_in_collector(size: str) -> None:
    from nika.net_env.p4_dc_gateway.lab import P4DcGateway

    env = P4DcGateway(topo_size=size)  # type: ignore[arg-type]
    path = P4DcGateway.default_probe_path(topo_size=size)
    target = next(s for s in env.model.services if s.ip == path.icmp_ip)
    assert path.icmp_ip == env.model.services[-1].ip
    assert target.attached_switch != env._collector().attached_switch


def test_path_ping_retries_once_after_transient_zero_reply(monkeypatch) -> None:
    from nika.net_env.base import ProbePath
    from nika.validation.symptom import probe

    outputs = iter(
        [
            "3 packets transmitted, 0 received, 100% packet loss",
            "3 packets transmitted, 3 received, 0% packet loss, ttl=62",
        ]
    )
    sleeps: list[float] = []
    monkeypatch.setattr(probe.time, "sleep", sleeps.append)
    runtime = SimpleNamespace(exec=lambda *_a, **_kw: next(outputs))
    path = ProbePath(src_host="client_1", dst_ip="10.100.0.10", icmp_ip="10.0.2.11")

    snap = probe.run_probe_snapshot(runtime, "path_ping", path)
    assert snap.ping_ok is True
    assert snap.extra["ping_received"] == 3
    assert sleeps == [1.0]
