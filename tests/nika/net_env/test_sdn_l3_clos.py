"""Unit and integration tests for sdn_l3_clos topology model and forwarding."""

from __future__ import annotations

import time

import pytest

from nika.net_env.sdn_l3_clos.fabric_manager import apply as fabric_apply
from nika.net_env.sdn_l3_clos.fabric_manager.apply import (
    apply_forwarding,
    prune_groups_for_down_link,
)
from nika.net_env.sdn_l3_clos.fabric_manager.forwarding_rules import (
    build_forwarding_rules,
)
from nika.net_env.sdn_l3_clos.topology_model import (
    VIRTUAL_ROUTER_MAC,
    build_clos_fabric_model,
    device_id,
    dpid_for_leaf,
    dpid_for_spine,
)
from nika.net_env.sdn_l3_clos.verify import verify_sdn_l3_clos_lab_startup
from nika.probes.network import http_ok, ping_ok
from nika.runtime.factory import runtime_for_session
from tests.support.integration_base import IntegrationTestCase


@pytest.mark.unit
def test_openflow_translation_distinguishes_drop_from_unsupported() -> None:
    from nika.net_env.sdn_l3_clos.fabric_manager import openflow

    ports = {"eth1": "3", "eth2": "5"}
    assert openflow._parse_actions("output:eth1,eth2,7", ports) == [
        {"type": "OUTPUT", "port": port} for port in ("3", "5", "7")
    ]
    assert openflow._parse_actions("drop", ports) == []
    assert openflow._parse_actions("unsupported", ports) is None
    with pytest.raises(KeyError, match="unknown OpenFlow port token"):
        openflow._parse_match("in_port=eth9", ports)
    arp = "arp,arp_op=1"
    assert openflow._parse_match(arp, ports) is None
    assert openflow._is_skippable_unsupported_flow({"match": arp})
    assert not openflow._is_skippable_unsupported_flow({"actions": "unsupported"})


@pytest.mark.unit
def test_ofport_map_lists_all_interfaces_in_one_exec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = build_clos_fabric_model("s")
    switch = model.leaves[0]
    calls: list[tuple[str, str]] = []

    def fake_exec(_runtime, host: str, cmd: str, timeout: float = 60.0) -> str:
        calls.append((host, cmd))
        rows = [
            f'"{port.name}",{index}'
            for index, port in enumerate(model.ports[switch], start=1)
        ]
        rows.append('"ovs-system",4294967295')
        rows.append('"missing",-1')
        return "\n".join(rows)

    monkeypatch.setattr(fabric_apply, "_exec", fake_exec)
    mapping = fabric_apply._ofport_map(object(), switch, model)
    assert calls == [
        (
            switch,
            "ovs-vsctl -f csv --no-heading --columns=name,ofport "
            "list Interface 2>/dev/null || true",
        )
    ]
    assert mapping == {
        port.name: str(index) for index, port in enumerate(model.ports[switch], start=1)
    }


@pytest.mark.unit
def test_apply_forwarding_prepares_each_switch_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = build_clos_fabric_model("s")
    dpids: list[str] = []
    ofports: list[str] = []
    monkeypatch.setattr(
        fabric_apply,
        "build_forwarding_rules",
        lambda _model: {"groups": [], "flows": []},
    )
    monkeypatch.setattr(
        fabric_apply, "_set_dpid", lambda _rt, switch, _dpid: dpids.append(switch)
    )
    monkeypatch.setattr(
        fabric_apply,
        "_ofport_map",
        lambda _rt, switch, _model: ofports.append(switch) or {},
    )
    monkeypatch.setattr(fabric_apply, "_clear_rest_flows_groups", lambda *_args: None)
    monkeypatch.setattr(fabric_apply, "onos_group_snapshot", lambda *_args: {})
    apply_forwarding(object(), model)  # type: ignore[arg-type]
    expected = list(model.leaves + model.spines)
    assert dpids == expected
    assert ofports == expected


@pytest.mark.unit
def test_leaf_and_spine_forwarding_rules() -> None:
    model = build_clos_fabric_model("s")
    rules = build_forwarding_rules(model)
    assert rules["ecmp_fanout"] == 2
    leaf_groups = [g for g in rules["groups"] if g["switch"] == "leaf_1"]
    assert len(leaf_groups) == model.leaf_count - 1
    for group in leaf_groups:
        assert group["type"] == "select"
        assert len(group["buckets"]) == 2
        assert group["device_id"] == device_id(dpid_for_leaf(1))

    spine_flows = [f for f in rules["flows"] if f["switch"] == "spine_1"]
    assert len(spine_flows) == model.leaf_count
    assert all(f["device_id"] == device_id(dpid_for_spine(1)) for f in spine_flows)

    # Leaf IPv4 routing matches the router's own MAC.
    flows = [
        f
        for f in rules["flows"]
        if f["switch"] == "leaf_1" and f["priority"] in (30000, 40000)
    ]
    spine_macs = {p.mac for p in model.ports["leaf_1"] if p.role == "spine"}
    assert flows
    ports = {p.name: str(i) for i, p in enumerate(model.ports["leaf_1"], start=1)}
    for flow in flows:
        mac = next(
            p.split("=", 1)[1] for p in flow["match"].split(",") if "dl_dst=" in p
        )
        assert mac in {VIRTUAL_ROUTER_MAC, *spine_macs} or mac.endswith(":0b")
        if flow["priority"] == 30000:
            assert mac == VIRTUAL_ROUTER_MAC
        body = fabric_apply.install_onos_flow_body(flow, ports)
        assert {"type": "ETH_DST", "mac": mac} in body["selector"]["criteria"]
    local = [f for f in flows if f["priority"] == 40000]
    assert len(local) == len(model.endpoints_on_leaf(1)) * (2 + len(spine_macs))


@pytest.mark.unit
def test_onos_batch_splits_large_command_payload() -> None:
    class Runtime:
        def __init__(self) -> None:
            self.commands: list[str] = []

        def exec(self, _node: str, command: str, **_kwargs) -> str:
            self.commands.append(command)
            return '[{"status": 200}]'

    runtime = Runtime()
    ops = [("POST", "/onos/v1/groups/of:1", {"payload": "x" * 1000})] * 100
    result = fabric_apply._onos_batch(runtime, ops)

    assert len(runtime.commands) > 1
    assert all(len(command) < 70_000 for command in runtime.commands)
    assert len(__import__("json").loads(result)) == len(runtime.commands)


@pytest.mark.unit
def test_is_transient_onos_failure_matches_connection_refused() -> None:
    assert fabric_apply._is_transient_onos_failure(
        {
            "path": "/onos/v1/groups/of:0000000000001001",
            "error": "<urlopen error [Errno 111] Connection refused>",
            "status": None,
        }
    )
    assert fabric_apply._is_transient_onos_failure({"status": 503, "error": "busy"})
    assert not fabric_apply._is_transient_onos_failure(
        {"status": 400, "error": "bad request"}
    )


@pytest.mark.unit
def test_onos_batch_resilient_retries_connection_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def fake_batch(_runtime, ops, **_kwargs):
        calls.append(len(ops))
        if len(calls) == 1:
            return __import__("json").dumps(
                [
                    {
                        "path": ops[0][1],
                        "error": "<urlopen error [Errno 111] Connection refused>",
                        "status": None,
                    }
                    for _ in ops
                ]
            )
        return __import__("json").dumps([{"path": op[1], "status": 200} for op in ops])

    monkeypatch.setattr(fabric_apply, "_onos_batch", fake_batch)
    monkeypatch.setattr(fabric_apply, "_recover_onos_rest", lambda *_a, **_k: True)
    monkeypatch.setattr(fabric_apply.time, "sleep", lambda *_a, **_k: None)

    ops = [
        ("POST", "/onos/v1/groups/of:0000000000001001", {"type": "SELECT"}),
        ("POST", "/onos/v1/groups/of:0000000000001002", {"type": "SELECT"}),
    ]
    result = fabric_apply.onos_batch_resilient(object(), ops, operation="group install")
    assert calls == [2, 2]
    assert all(item["status"] == 200 for item in __import__("json").loads(result))


@pytest.mark.unit
def test_recover_onos_rest_does_not_restart_live_jvm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preserve sdn_controller_crash: do not start a second Karaf while JVM lives."""
    started: list[bool] = []

    monkeypatch.setattr(fabric_apply, "wait_for_onos", lambda *_a, **_k: False)
    monkeypatch.setattr(fabric_apply, "_onos_jvm_alive", lambda _r: True)
    monkeypatch.setattr(
        fabric_apply, "_start_onos_service", lambda _r: started.append(True)
    )

    assert fabric_apply._recover_onos_rest(object(), timeout_sec=60.0) is False
    assert started == []


@pytest.mark.unit
def test_onos_batch_resilient_treats_delete_404_as_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_batch(_runtime, ops, **_kwargs):
        return __import__("json").dumps(
            [{"path": op[1], "status": 404, "error": "not found"} for op in ops]
        )

    monkeypatch.setattr(fabric_apply, "_onos_batch", fake_batch)
    ops = [("DELETE", "/onos/v1/groups/of:1/cookie", None)]
    result = fabric_apply.onos_batch_resilient(object(), ops, operation="fabric clear")
    assert __import__("json").loads(result)[0]["status"] == 404


@pytest.mark.unit
def test_onos_batch_resilient_does_not_retry_invalid_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"n": 0}

    def fake_batch(_runtime, ops, **_kwargs):
        calls["n"] += 1
        return "not-json"

    monkeypatch.setattr(fabric_apply, "_onos_batch", fake_batch)
    with pytest.raises(RuntimeError, match="invalid JSON"):
        fabric_apply.onos_batch_resilient(
            object(),
            [("POST", "/onos/v1/groups/of:1", {})],
            operation="group install",
        )
    assert calls["n"] == 1


@pytest.mark.unit
def test_prune_groups_removes_only_failed_link_buckets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = build_clos_fabric_model("s")
    batches: list[list[tuple[str, str, dict | None]]] = []
    waits: list[set[tuple[str, str, str]]] = []

    monkeypatch.setattr(
        fabric_apply,
        "_ofport_map",
        lambda _runtime, switch, _model: {
            port.name: str(index)
            for index, port in enumerate(model.ports[switch], start=1)
        },
    )
    monkeypatch.setattr(
        fabric_apply,
        "_bucket_ids_for_output_port",
        lambda _runtime, _device_id, _cookie, output_port: [f"bucket-{output_port}"],
    )

    def record_batch(_runtime, ops):
        batches.append(ops)
        return "[" + ",".join('{"status": 200}' for _ in ops) + "]"

    def record_wait(_runtime, expected, *, timeout_sec=30.0):
        waits.append(expected)
        return True

    monkeypatch.setattr(fabric_apply, "_onos_batch", record_batch)
    monkeypatch.setattr(fabric_apply, "_wait_for_group_bucket_removal", record_wait)

    prune_groups_for_down_link(
        object(),
        model,
        leaf="leaf_1",
        spine="spine_1",  # type: ignore[arg-type]
    )

    assert [[method for method, _path, _body in batch] for batch in batches] == [
        ["DELETE"] * 6
    ]
    assert all("/buckets/bucket-" in path for _method, path, _body in batches[0])
    assert len(waits) == 1
    assert len(waits[0]) == 6


@pytest.mark.unit
def test_device_ids_and_local_arp_translation_at_all_sizes() -> None:
    """Multi-host racks must keep local ARP flood rules installable."""
    for size in ("s", "m", "l"):
        model = build_clos_fabric_model(size)
        assert len(model.expected_device_ids()) == model.spine_count + model.leaf_count
        arp = [
            f for f in build_forwarding_rules(model)["flows"] if f["priority"] == 42000
        ]
        assert arp
        for flow in arp:
            ports = {
                p.name: str(i)
                for i, p in enumerate(model.ports[flow["switch"]], start=1)
            }
            body = fabric_apply.install_onos_flow_body(flow, ports)
            assert body is not None, (size, flow["match"], flow["actions"])


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["group", "flow"])
def test_apply_forwarding_fails_on_build_error(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    def fail_build(*_args):
        raise KeyError("missing port")

    model = build_clos_fabric_model("s")
    rules = {"groups": [], "flows": []}
    rules[f"{kind}s"].append({"switch": "leaf_1", "device_id": "of:1"})
    monkeypatch.setattr(fabric_apply, "build_forwarding_rules", lambda _model: rules)
    monkeypatch.setattr(fabric_apply, "_set_dpid", lambda *_args: None)
    monkeypatch.setattr(fabric_apply, "_ofport_map", lambda *_args: {})
    monkeypatch.setattr(fabric_apply, "_clear_rest_flows_groups", lambda *_args: None)
    monkeypatch.setattr(fabric_apply, "onos_group_snapshot", lambda *_args: {})
    monkeypatch.setattr(fabric_apply, f"_install_onos_{kind}_body", fail_build)

    with pytest.raises(RuntimeError, match=f"ONOS {kind} build failed on leaf_1"):
        apply_forwarding(object(), model)  # type: ignore[arg-type]


@pytest.mark.integration
@pytest.mark.usefixtures("docker_daemon")
class SDNL3ClosTopologyChangeTest(IntegrationTestCase):
    """SDN Clos dataplane recovery and startup validation regressions."""

    def test_leaf_spine_link_down_recovers(self) -> None:
        session_id = self._start_env("sdn_l3_clos", ["-s", "s"])
        try:
            row = self._assert_session_ready(session_id, "sdn_l3_clos")
            runtime = runtime_for_session(row)
            assert (
                runtime.exec(
                    "fabric_mgr", "test ! -e /tmp/onos_batch.py && echo clean"
                ).strip()
                == "clean"
            )
            model = build_clos_fabric_model("s")
            src = model.client_endpoints()[0]
            same = next(w for w in model.web_endpoints() if w.leaf_id == src.leaf_id)
            dst = next(w for w in model.web_endpoints() if w.leaf_id != src.leaf_id)

            assert ping_ok(runtime, src.name, same.ip)
            assert http_ok(runtime, src.name, f"http://{same.ip}/")
            assert ping_ok(runtime, src.name, dst.ip)
            assert http_ok(runtime, src.name, f"http://{dst.ip}/")

            leaf, spine = "leaf_1", "spine_1"
            leaf_port = model.port_to_peer(leaf, spine)
            assert leaf_port is not None

            runtime.set_interface_state(leaf, leaf_port.name, "down")
            prune_groups_for_down_link(runtime, model, leaf=leaf, spine=spine)
            time.sleep(5)
            assert ping_ok(runtime, src.name, dst.ip)

            runtime.set_interface_state(leaf, leaf_port.name, "up")
            apply_forwarding(runtime, model)
            time.sleep(5)
            assert ping_ok(runtime, src.name, same.ip)
            assert http_ok(runtime, src.name, f"http://{same.ip}/")
            assert ping_ok(runtime, src.name, dst.ip)
            assert http_ok(runtime, src.name, f"http://{dst.ip}/")
        finally:
            self._close_session(session_id)

    def test_startup_rejects_broken_same_rack_arp(self) -> None:
        session_id = self._start_env("sdn_l3_clos", ["-s", "s"])
        try:
            row = self._assert_session_ready(session_id, "sdn_l3_clos")
            runtime = runtime_for_session(row)
            model = build_clos_fabric_model("s")
            src = model.client_endpoints()[0]
            same = next(w for w in model.web_endpoints() if w.leaf_id == src.leaf_id)
            leaf = model.leaves[src.leaf_id - 1]
            source_port = model.port_to_peer(leaf, src.name)
            assert source_port is not None

            assert ping_ok(runtime, src.name, same.ip)
            assert http_ok(runtime, src.name, f"http://{same.ip}/")

            runtime.exec(
                leaf,
                "ovs-ofctl -O OpenFlow13 add-flow "
                f"{leaf} 'table=0,priority=65000,arp,"
                f"in_port={source_port.name},actions=drop'",
            )
            runtime.exec(src.name, f"ip neigh del {same.ip} dev eth0 || true")

            flows = runtime.exec(leaf, f"ovs-ofctl -O OpenFlow13 dump-flows {leaf}")
            assert "priority=65000" in flows

            result = verify_sdn_l3_clos_lab_startup(
                runtime,
                scenario_name="sdn_l3_clos",
                model=model,
            )
            assert not result["verified"]
            assert not result["checks"]["same_rack_ping"]
            assert result["checks"]["cross_rack_ping"]
        finally:
            self._close_session(session_id)
