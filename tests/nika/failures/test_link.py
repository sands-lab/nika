"""Unit tests for controller-side link faults (no Docker)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest

import nika.failures.link_interface.link as link_mod
from nika.execution.fault_inject import PreparedFailure, inject_prepared_failure
from nika.execution.presence import clear_injected_failure
from nika.failures.link_interface.link import (
    LinkCapacityBottleneck,
    LinkDetach,
    LinkDetachParams,
    LinkFailure,
    LinkFailureParams,
    LinkFlap,
    LinkFlapParams,
    parse_ip_route_json,
    static_route_replace_command,
)
from nika.failures.support.tbf import tbf_shape
from nika.runtime.base import RuntimeCapabilityError
from nika.utils.session_store import SessionStore
from tests.support.net_env import target_topology

pytestmark = pytest.mark.unit


def _failure(cls, runtime, **attrs):
    failure = cls(None)
    failure.runtime = runtime
    failure.net_env = SimpleNamespace(backend=runtime.backend)
    for key, value in attrs.items():
        setattr(failure, key, value)
    return failure


@pytest.fixture
def host_controller(monkeypatch):
    controller = MagicMock(spec_set=link_mod.HostTcController)
    monkeypatch.setattr(link_mod, "HostTcController", lambda _runtime: controller)
    return controller


def test_link_flap_records_and_uses_the_host_peer(
    monkeypatch, tmp_path, host_controller
) -> None:
    runtime = SimpleNamespace(backend="containerlab")
    host_controller.peer_name.return_value = "nwabc123"
    host_controller.link_flap_running.return_value = True
    failure = _failure(LinkFlap, runtime)
    params = LinkFlapParams(host_name="leaf1", intf_name="eth1", down_time=1, up_time=1)
    store = SessionStore(tmp_path / "sessions", tmp_path / "index.db")
    store.create_session({"session_id": "flap"})
    session = SimpleNamespace(
        session_id="flap",
        session_dir=tmp_path,
        store=store,
        lab_name="test",
        scenario_name="lab",
        update_session=MagicMock(),
        write_gt=MagicMock(),
    )
    monkeypatch.setattr(
        "nika.execution.fault_inject.bind_session_dir", lambda path: None
    )
    failure.net_env.align_saved_configs = MagicMock()
    failure.get_task_description = MagicMock(return_value="Diagnose")
    failure.get_ground_truth = MagicMock()
    try:
        result = inject_prepared_failure(
            session, ["link_flap"], PreparedFailure(failure, params)
        )
    finally:
        clear_injected_failure(session.session_id)
    assert result["verified"] is True
    host_controller.start_link_flap.assert_called_once_with("nwabc123", 1, 1)
    assert failure.verify_fault(params)["verified"] is True
    assert failure.recover_fault(params)["verified"] is False
    host_controller.link_flap_running.assert_called_with("nwabc123")
    host_controller.stop_link_flap.assert_called_once_with("nwabc123")

    [injection] = store.list_failure_injections(session_id="flap")
    assert injection["status"] == "injected"
    row = injection["injection_params"]
    assert row["resolved_params"]["host_name"] == "leaf1"
    assert row["_controller_target"] == "nwabc123"
    assert row["faulty_intf"] == "eth1"

    host_controller.reset_mock()
    held = _failure(LinkFlap, runtime, _controller_target="nwrecorded")
    assert held.verify_fault(params)["verified"]
    host_controller.peer_name.assert_not_called()
    host_controller.link_flap_running.assert_called_once_with("nwrecorded")


@pytest.mark.parametrize(
    ("cls", "method"),
    [
        (LinkFlap, "inject_fault"),
        (LinkFailure, "verify_fault"),
        (LinkCapacityBottleneck, "recover_fault"),
    ],
)
def test_host_link_faults_raise_when_the_host_peer_is_missing(
    host_controller, cls, method
) -> None:
    runtime = SimpleNamespace(
        backend="containerlab",
        get_interface_operstate=lambda host, intf: "down",
        tc_clear_intf=MagicMock(),
    )
    host_controller.peer_name.side_effect = RuntimeCapabilityError(
        "host veth is absent"
    )
    host_controller.egress_dev.side_effect = RuntimeCapabilityError(
        "host veth is absent"
    )
    failure = _failure(cls, runtime)
    with pytest.raises(RuntimeCapabilityError, match="absent"):
        getattr(failure, method)(cls.Params(host_name="leaf1", intf_name="eth1"))
    host_controller.link_peer_down.assert_not_called()
    host_controller.clear.assert_not_called()
    runtime.tc_clear_intf.assert_not_called()


def test_shared_lan_outage_isolates_only_the_selected_port(monkeypatch):
    runtime = SimpleNamespace(backend="kathara")
    problem = _failure(LinkFailure, runtime)
    problem.net_env._target_topology = target_topology(
        [("lan", ("a:eth0", "b:eth1", "c:eth0"))]
    )
    controller = MagicMock()
    readings = iter(["down", "up"])

    def attachment(host, intf, *, states=None):
        assert (host, intf) == ("b", "eth1")
        if states is not None:
            states[host, intf] = next(readings)
        return "vethB"

    controller.attachment_dev.side_effect = attachment
    controller.link_peer_down.return_value = True
    monkeypatch.setattr(link_mod, "HostTcController", lambda rt: controller)
    params = LinkFailureParams(host_name="b", intf_name="eth1")

    problem.inject_fault(params)
    assert problem.verify_fault(params)["verified"]
    assert problem.recover_fault(params)["verified"]
    controller.attachment_dev.assert_any_call("b", "eth1")
    assert controller.set_port_state.call_args_list == [
        call("vethB", "down"),
        call("vethB", "up"),
    ]
    controller.link_peer_down.assert_called_once_with("vethB")
    controller.set_link_down.assert_not_called()
    controller.set_link_up.assert_not_called()


def test_direct_link_without_host_port_never_changes_node_state():
    from Kathara.model.Lab import Lab

    lab = Lab("direct")
    for host in ("a", "b"):
        lab.new_machine(host, image="base")
        lab.connect_machine_to_link(host, "wire")
    lab.links["wire"].add_meta("type", "p2p")
    runtime = SimpleNamespace(backend="kathara", set_interface_state=MagicMock())
    problem = _failure(LinkFailure, runtime)
    problem.net_env.lab = lab
    runtime._net_env = problem.net_env

    with pytest.raises(RuntimeCapabilityError, match="No host attachment"):
        problem.inject_fault(LinkFailureParams(host_name="b", intf_name="eth0"))
    runtime.set_interface_state.assert_not_called()


def _detach_runtime(*, intf_present: bool):
    holder = MagicMock()
    holder.id = "holder1"
    node = MagicMock()
    node.id = "node1"
    node.client.containers.run.return_value = holder

    def _exec(_host, cmd, **_kwargs):
        if "/sys/class/net/" in cmd and "master" in cmd:
            return "NONE\n"
        if "/sys/class/net/" in cmd and "/flags" in cmd:
            return "0x1003\n"
        return "[]"

    runtime = SimpleNamespace(
        backend="containerlab",
        lab_name="lab",
        get_container=lambda host: node,
        interface_exists=lambda host, intf: intf_present,
        exec=_exec,
    )
    return runtime, holder


@pytest.mark.parametrize("outcome", ["detached", "still present", "reload failed"])
def test_link_detach_holder_follows_inject_outcome(monkeypatch, outcome) -> None:
    runtime, holder = _detach_runtime(intf_present=outcome != "detached")
    failure = _failure(LinkDetach, runtime)
    params = LinkDetachParams(host_name="leaf1", intf_name="eth1")
    monkeypatch.setattr(link_mod, "native_fault_ops", lambda *a, **k: None)
    monkeypatch.setattr(link_mod, "nika_image", lambda name: "nika/base:x")
    monkeypatch.setattr(failure, "_move_netns", lambda *a, **k: None)
    if outcome == "detached":
        failure.inject_fault(params)
        holder.remove.assert_not_called()
        assert failure._detach_holder == "holder1"
        return
    if outcome == "reload failed":
        holder.reload.side_effect = RuntimeError(outcome)
        holder.remove.side_effect = RuntimeError("cleanup failed")
    else:
        monkeypatch.setattr(
            link_mod, "time", SimpleNamespace(time=iter([0.0, 6.0]).__next__)
        )
    with pytest.raises(RuntimeError, match=outcome) as error:
        failure.inject_fault(params)
    holder.remove.assert_called_once_with(force=True, v=True)
    assert failure._detach_holder is None
    if outcome == "reload failed":
        assert "cleanup failed" in error.value.__notes__[0]


def test_link_detach_preserves_interface_for_recovery_retry(monkeypatch):
    runtime, holder = _detach_runtime(intf_present=True)
    node = runtime.get_container("leaf1")
    node.client.containers.get.return_value = holder
    # At 18 Mbit/s tc displays a configured 2048-byte burst as 2047 bytes.
    qdisc = '[{"kind":"tbf","root":true,"options":{"rate":2250000,"burst":2047,"limit":16384}}]'
    failure = _failure(
        LinkDetach,
        runtime,
        _detach_holder=holder.id,
        _saved_tbf=tbf_shape(qdisc),
        _saved_master="br0",
    )
    runtime.exec = MagicMock(
        side_effect=[qdisc.replace("2047", "2046"), qdisc, "0x1003\n", "MASTER:br0\n"]
    )
    restore = MagicMock()
    monkeypatch.setattr(link_mod, "checked_exec", restore)
    move = MagicMock(side_effect=[RuntimeError("move failed"), None])
    monkeypatch.setattr(failure, "_move_netns", move)
    monkeypatch.setattr(link_mod, "native_fault_ops", lambda *args: None)
    monkeypatch.setattr(link_mod, "restore_endpoint_network", lambda *args: None)
    params = LinkDetachParams(host_name="leaf1", intf_name="eth1")

    with pytest.raises(RuntimeError, match="move failed"):
        failure.recover_fault(params)
    holder.remove.assert_not_called()
    assert failure.recover_fault(params)["verified"]
    assert move.call_count == 2
    holder.remove.assert_called_once_with(force=True, v=True)
    bridge, link_up, *queues = [call.args[2] for call in restore.call_args_list]
    assert bridge == "ip link set dev eth1 master br0"
    assert link_up == "ip link set dev eth1 up"
    assert [command.split("burst ")[1] for command in queues] == [
        "2047b limit 16384b",
        "2048b limit 16384b",
    ]


def test_link_detach_recovery_fails_while_the_port_is_outside_its_bridge(monkeypatch):
    runtime, _holder = _detach_runtime(intf_present=True)
    failure = _failure(LinkDetach, runtime, _saved_master="br0")
    monkeypatch.setattr(link_mod, "checked_exec", MagicMock())
    monkeypatch.setattr(link_mod, "native_fault_ops", lambda *_args: None)
    monkeypatch.setattr(link_mod, "restore_endpoint_network", lambda *_args: None)
    params = LinkDetachParams(host_name="leaf1", intf_name="eth1")
    assert not failure.recover_fault(params)["verified"]


def test_link_detach_preserves_holder_when_post_move_check_raises(monkeypatch):
    runtime, holder = _detach_runtime(intf_present=False)
    runtime.interface_exists = MagicMock(side_effect=RuntimeError("docker exec lost"))
    failure = _failure(LinkDetach, runtime)
    params = LinkDetachParams(host_name="leaf1", intf_name="eth1")
    monkeypatch.setattr(link_mod, "native_fault_ops", lambda *a, **k: None)
    monkeypatch.setattr(link_mod, "nika_image", lambda name: "nika/base:x")
    monkeypatch.setattr(failure, "_move_netns", MagicMock())

    with pytest.raises(RuntimeError, match="docker exec lost"):
        failure.inject_fault(params)
    holder.remove.assert_not_called()
    assert failure._detach_holder == "holder1"


def test_link_detach_interface_master_and_admin_up_checks(monkeypatch):
    runtime, _holder = _detach_runtime(intf_present=True)
    failure = _failure(LinkDetach, runtime, _saved_master="")

    for bad in ("", "MISSING", "unexpected"):
        runtime.exec = lambda *_a, _b=bad, **_k: _b
        with pytest.raises(RuntimeError, match="Cannot determine master device"):
            failure._interface_master("leaf1", "eth1")

    runtime.exec = lambda *_a, **_k: "NONE\n"
    assert failure._interface_master("leaf1", "eth1") == ""
    runtime.exec = lambda *_a, **_k: "MASTER:br0\n"
    assert failure._interface_master("leaf1", "eth1") == "br0"

    # Admin-down flags fail recovery verification even when interface exists.
    def admin_down(_host, cmd, **_kw):
        if "/flags" in cmd:
            return "0x1002\n"
        if "master" in cmd:
            return "NONE\n"
        return "[]"

    runtime.exec = admin_down
    monkeypatch.setattr(link_mod, "checked_exec", MagicMock())
    monkeypatch.setattr(link_mod, "native_fault_ops", lambda *_args: None)
    monkeypatch.setattr(link_mod, "restore_endpoint_network", lambda *_args: None)
    result = failure.recover_fault(
        LinkDetachParams(host_name="leaf1", intf_name="eth1")
    )
    assert result["verified"] is False
    assert result["details"]["interface_admin_up"] is False


def test_link_detach_verify_uses_nos_port_when_the_provider_follows_link(
    monkeypatch,
) -> None:
    class Ops:
        def __init__(self, up: bool, follows: bool = True) -> None:
            self.up = up
            self.port_follows_link = follows

        def interface_up(self, intf: str) -> bool:
            return self.up

    runtime = SimpleNamespace(
        backend="containerlab", interface_exists=lambda host, intf: False
    )
    params = LinkDetachParams(host_name="leaf1", intf_name="eth1")
    failure = _failure(LinkDetach, runtime)

    monkeypatch.setattr(link_mod, "native_fault_ops", lambda *a, **k: Ops(False))
    down = failure.verify_fault(params)
    assert down["verified"] is True and down["details"]["router_port_up"] is False

    monkeypatch.setattr(link_mod, "native_fault_ops", lambda *a, **k: Ops(True))
    assert failure.verify_fault(params)["verified"] is False

    monkeypatch.setattr(
        link_mod, "native_fault_ops", lambda *a, **k: Ops(True, follows=False)
    )
    xrd = failure.verify_fault(params)
    assert xrd["verified"] is True and "router_port_up" not in xrd["details"]

    monkeypatch.setattr(link_mod, "native_fault_ops", lambda *a, **k: None)
    linux = failure.verify_fault(
        LinkDetachParams(host_name="client1", intf_name="eth1")
    )
    assert linux["verified"] is True and "router_port_up" not in linux["details"]


def test_static_route_replace_skips_dynamic_and_keeps_onlink_nexthops() -> None:
    skipped = [
        ("-6", {"dst": "default", "gateway": "fe80::1", "protocol": "ra"}),
        ("-6", {"dst": "1000:10::/64", "protocol": "kernel"}),
        (
            "-4",
            {
                "dst": "10.0.0.0/8",
                "protocol": "boot",
                "nexthops": [{"gateway": "10.0.0.1", "dev": "eth2"}],
            },
        ),
        ("-4", {"dst": "default", "table": 255}),
    ]
    for family, route in skipped:
        assert static_route_replace_command(family, route, "eth1") is None
    default = static_route_replace_command(
        "-6",
        {
            "dst": "default",
            "gateway": "1000:10::24",
            "protocol": "boot",
            "metric": 1024,
        },
        "eth1",
    )
    assert (
        default is not None and "via 1000:10::24" in default and "proto boot" in default
    )
    link_local = static_route_replace_command(
        "-6", {"dst": "default", "gateway": "fe80::1", "protocol": "static"}, "eth1"
    )
    assert link_local is not None and link_local.endswith("onlink")
    tabled = static_route_replace_command(
        "-4",
        {
            "dst": "10.9.0.0/16",
            "gateway": "10.1.1.1",
            "protocol": "boot",
            "table": 100,
            "src": "10.1.1.2",
        },
        "eth1",
    )
    assert tabled is not None and "table 100" in tabled and "src 10.1.1.2" in tabled
    multipath = static_route_replace_command(
        "-4",
        {
            "dst": "10.0.0.0/8",
            "protocol": "boot",
            "nexthops": [
                {"gateway": "10.0.0.1", "dev": "eth1", "weight": 1},
                {"gateway": "10.0.0.2", "dev": "eth1", "weight": 1},
            ],
        },
        "eth1",
    )
    assert multipath is not None and multipath.count("nexthop") == 2


def test_parse_ip_route_json_and_restore_surfaces_replace_failure() -> None:
    assert parse_ip_route_json("") == []
    assert parse_ip_route_json("[]") == []
    assert parse_ip_route_json("not-json") is None
    runtime = SimpleNamespace(
        backend="containerlab",
        exec=lambda host, cmd: "RTNETLINK: File exists",
    )
    failure = _failure(LinkDetach, runtime)
    failure._saved_routes = [
        "ip -6 route replace default via 1000:10::24 proto boot dev eth1"
    ]
    with pytest.raises(RuntimeError, match="restoring route failed"):
        failure._restore_l3_state("client1", "eth1")
    runtime.exec = lambda host, cmd: "NIKA_ROUTE_OK"
    failure._restore_l3_state("client1", "eth1")
    assert failure._saved_routes == []


def test_link_down_uses_selected_backbone_and_restores_both_xrd_ports(monkeypatch):
    from nika.failures.registry import create_failure
    from nika.validation.symptom.probe import resolve_probe_path

    problem = create_failure(
        ["link_down"],
        "isp_dfn-bwin",
        offline=True,
        backend="kathara",
        device_profile="iosxr",
        igp="isis",
    )
    params = problem.resolve_params(
        dict(
            host_name="berlin",
            intf_name="eth7",
            symptom_host="pc_berlin",
            probe_dst_ip="10.254.0.34",
            peer_host="pc_nuernberg",
        )
    )
    path = resolve_probe_path(problem.scenario_name, params, net_env=problem.net_env)
    assert (path.src_host, path.dst_ip) == ("pc_berlin", "10.254.0.34")

    runtime = MagicMock(backend="kathara")
    problem.runtime = runtime
    runtime.exec.return_value = "XR_COMMIT_OK\n"
    runtime.get_interface_operstate.return_value = "down"
    peer = link_mod._link_peer(problem.net_env, "berlin", "eth7")
    assert peer is not None and peer[0] == "nuernberg"
    controller = MagicMock()

    def peer_name(host, intf, *, states=None):
        assert (host, intf) == ("berlin", "eth7")
        if states is not None:
            state = runtime.get_interface_operstate(host, intf)
            states[(host, intf)] = state
            states[peer] = state
        return "veth-berlin"

    controller.peer_name.side_effect = peer_name
    controller.wire_ends.return_value = ["veth-berlin", "veth-nuernberg"]
    controller.link_peer_down.return_value = True
    monkeypatch.setattr(link_mod, "HostTcController", lambda rt: controller)
    ops = MagicMock()
    monkeypatch.setattr(link_mod, "native_fault_ops", lambda *_: ops)
    problem.inject_fault(params)
    controller.set_link_down.assert_called_once_with("berlin", "eth7")
    assert [call.args[0] for call in runtime.exec.call_args_list] == [
        "berlin",
        "nuernberg",
    ]
    assert all(" shutdown" in call.args[1] for call in runtime.exec.call_args_list)
    ops.interface_up.return_value = True
    assert not problem.verify_fault(params)["verified"]
    ops.interface_up.return_value = False
    assert problem.verify_fault(params)["verified"]
    step = problem.oracle_playbook(params).steps[0]
    assert step.args["command"] == "show interfaces GigabitEthernet0/0/0/7"
    assert not step.expect("GigabitEthernet0/0/0/7 is Up, ipv4 protocol is Up")
    assert step.expect(
        "GigabitEthernet0/0/0/7 is administratively down, line protocol is down"
    )
    ops.interface_up.return_value = True
    runtime.get_interface_operstate.return_value = "up"
    runtime.exec.reset_mock()
    assert problem.recover_fault(params)["verified"]
    controller.set_link_up.assert_called_once_with("veth-berlin")
    assert [
        call.args[0]
        for call in runtime.exec.call_args_list
        if "no shutdown" in call.args[1]
    ] == ["berlin", "nuernberg"]
