"""Host link selection, direction and ownership of controller workers."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from nika.runtime.base import RuntimeCapabilityError
from nika.runtime.kathara.bridge import bridge_ends
from nika.runtime.kathara.wires import _wire_pairs
from nika.runtime.shared.host_tc import HostTcController
from nika.runtime.shared.processes import process_identity

pytestmark = pytest.mark.unit

# iproute2 6.1 ``tc filter show dev <peer> ingress`` after
# ``tc filter replace ... matchall action mirred egress redirect dev <far>``.
_MIRRED_INGRESS = """\
filter protocol all pref 1 matchall chain 0
filter protocol all pref 1 matchall chain 0 handle 0x1
  action order 1: mirred (Egress Redirect to device nw12ab34567890) stolen
	index 1 ref 1 bind 1
"""


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (_MIRRED_INGRESS, "nw12ab34567890"),
        ("filter protocol all pref 1 matchall chain 0\n", None),
    ],
)
def test_wire_partner_reads_mirred_redirect_device(
    output: str, expected: str | None
) -> None:
    controller = HostTcController(object())
    controller._run = lambda *args: output
    assert controller.wire_partner("nw111111111111") == expected


@pytest.mark.parametrize("all_labs", [False, True])
def test_cleanup_stops_owned_worker_and_preserves_stale_identity(
    monkeypatch, tmp_path, all_labs
) -> None:
    monkeypatch.setattr("nika.runtime.shared.host_tc._flap_dir", lambda: tmp_path)
    controller = HostTcController(SimpleNamespace(lab_name="test_cleanup"))
    workers = [
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        for _ in range(2)
    ]
    try:
        for name, worker in zip(("owned", "stale"), workers, strict=True):
            identity = process_identity(worker.pid)
            if name == "stale":
                identity[1] += 1
            path = Path(controller._flap_pid_path(name))
            assert path.parent == tmp_path
            path.write_text(json.dumps(identity))

        other = tmp_path / "other-lab.pid"
        other.write_text("null")

        def run(*args):
            return subprocess.check_output(args, text=True)

        monkeypatch.setattr(HostTcController, "_run", staticmethod(run))
        HostTcController.cleanup_lab("test_cleanup", all_labs=all_labs)
        assert workers[0].wait(timeout=5) != 0
        assert workers[1].poll() is None
        assert list(tmp_path.glob("*.pid")) == ([] if all_labs else [other])
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.kill()
            worker.wait(timeout=5)


def test_missing_lab_does_not_stop_other_workers(monkeypatch) -> None:
    def run(*args):
        raise AssertionError("A missing lab must not run host cleanup")

    monkeypatch.setattr(HostTcController, "_run", staticmethod(run))
    HostTcController.cleanup_lab(None)


@pytest.fixture
def bridge_controller():
    from Kathara.model.Lab import Lab

    lab = Lab("bridge")
    net = "a" * 64
    devices = {}
    for name, number in (("a", 1), ("b", 3)):
        lab.new_machine(name, image="base")
        lab.connect_machine_to_link(name, "wire", machine_iface_number=number)
        devices[name] = SimpleNamespace(
            id=name,
            reload=lambda: None,
            exec_run=lambda cmd, node=name: (
                0,
                {"a": b"41 40 up", "b": b"43 42 down"}[node],
            ),
            attrs={
                "HostConfig": {"NetworkMode": "wire"},
                "State": {"Pid": 10},
                "NetworkSettings": {
                    "Networks": {
                        "wire": {
                            "NetworkID": net,
                            "DriverOpts": {"kathara.iface": str(number)},
                        }
                    }
                },
            },
        )
    return HostTcController(
        SimpleNamespace(
            backend="kathara",
            _net_env=SimpleNamespace(lab=lab),
            get_container=devices.__getitem__,
        )
    )


_BRIDGE_PORTS = (
    "43: vethB@if42: <UP> master kt-aaaaaaaaaaaa link-netnsid 3\n"
    "41: vethA@if40: <UP> master kt-aaaaaaaaaaaa link-netnsid 2\n"
)


def test_redirects_require_an_isolated_two_port_bridge():
    bridges = {"kt-aaaaaaaaaaaa"}
    other = _BRIDGE_PORTS.replace("kt-aaaaaaaaaaaa", "kt-bbbbbbbbbbbb")
    assert _wire_pairs(bridges, other + _BRIDGE_PORTS) == [("vethB", "vethA")]
    with pytest.raises(RuntimeCapabilityError):
        _wire_pairs(bridges, other)
    with pytest.raises(RuntimeCapabilityError):
        _wire_pairs(
            bridges, _BRIDGE_PORTS + "45: tap0: <UP> master kt-aaaaaaaaaaaa state UP\n"
        )


def test_bridge_rechecks_namespaces_and_publishes_only_verified_states(
    bridge_controller,
):
    runtime = bridge_controller.runtime
    for node in ("a", "b"):
        runtime.get_container(node).attrs["NetworkSettings"].update(
            SandboxID=node * 64, SandboxKey=f"/var/run/docker/netns/{node * 12}"
        )

    rows = {
        "eth1": "40: eth1@if41: <UP> mtu 1500 state UP mode DEFAULT",
        "eth3": "42: eth3@if43: <UP> mtu 1500 state UP mode DEFAULT",
    }

    def read(*args):
        return rows[args[-1]]

    def resolve(states):
        return bridge_ends(
            runtime, "a", "eth1", lambda _: _BRIDGE_PORTS, host_run=read, states=states
        )

    states = {}
    assert resolve(states) == ("vethA", "vethB")
    assert states == {("a", "eth1"): "up", ("b", "eth3"): "up"}

    rows["eth3"] = rows["eth3"].replace("@if43", "@if50")
    states = {}
    with pytest.raises(RuntimeCapabilityError, match="matching host veths"):
        resolve(states)
    assert states == {}

    def inaccessible(*args):
        raise RuntimeCapabilityError("Docker namespace is not mounted locally")

    bridge_ends(
        runtime,
        "a",
        "eth1",
        lambda _: _BRIDGE_PORTS,
        host_run=inaccessible,
        states=states,
    )
    assert states == {("a", "eth1"): "up", ("b", "eth3"): "down"}


def test_bridge_rejects_different_docker_networks(bridge_controller):
    runtime = bridge_controller.runtime
    runtime.get_container("b").attrs["NetworkSettings"]["Networks"]["wire"][
        "NetworkID"
    ] = "c" * 64
    with pytest.raises(RuntimeCapabilityError, match="network mismatch"):
        bridge_ends(runtime, "a", "eth1", lambda _: _BRIDGE_PORTS)


def test_unrelated_sandbox_handle_never_reaches_nsenter(bridge_controller):
    runtime = bridge_controller.runtime
    runtime.get_container("a").attrs["NetworkSettings"].update(
        SandboxID="a" * 64, SandboxKey="/var/run/docker/netns/bbbbbbbbbbbb"
    )

    def forbidden(*args):
        pytest.fail("attempt to enter an unrelated namespace")

    assert bridge_ends(
        runtime, "a", "eth1", lambda _: _BRIDGE_PORTS, host_run=forbidden
    ) == ("vethA", "vethB")


def test_bridge_loss_uses_receiver_port_and_flap_targets_both_ends(bridge_controller):
    commands = []

    def run(*args):
        commands.append(args)
        return _BRIDGE_PORTS

    bridge_controller._command = run
    assert bridge_controller.set_netem_loss("a", "eth1", 0.25) == "vethB"
    assert commands == [
        ("ip", "-o", "link", "show", "master", "kt-aaaaaaaaaaaa"),
        ("tc", "qdisc", "replace", "dev", "vethB", "root", "netem", "loss", "0.25%"),
    ]
    assert bridge_controller.wire_ends("vethA") == ["vethA", "vethB"]
    assert bridge_controller.egress_dev("b", "eth3") == "vethA"


@pytest.mark.parametrize(
    "ports",
    [
        _BRIDGE_PORTS.replace("@if40", "@if90"),
        _BRIDGE_PORTS
        + "45: unrelated@if44: <UP> master kt-aaaaaaaaaaaa link-netnsid 4\n",
        "",
    ],
)
def test_bridge_refuses_unverified_ports_without_node_fallback(
    bridge_controller, ports
):
    def run(*args):
        assert args[:4] == ("ip", "-o", "link", "show")
        return ports

    bridge_controller._command = run
    with pytest.raises(RuntimeCapabilityError, match="matching host veths"):
        bridge_controller.set_tbf("a", "eth1", "1mbit", "64kb", "256kb")


def test_stop_flap_restores_both_ports_and_reports_partial_failure(bridge_controller):
    restored = []

    def run(*args):
        if args[:4] == ("ip", "link", "set", "dev"):
            restored.append(args[4])
            if args[4] == "vethA":
                raise RuntimeCapabilityError("missing port")
        return _BRIDGE_PORTS

    bridge_controller.runtime.lab_name = "bridge"
    bridge_controller._command = run
    peer = bridge_controller.peer_name("a", "eth1")
    with pytest.raises(RuntimeCapabilityError, match="vethA"):
        bridge_controller.stop_link_flap(peer)
    assert restored == ["vethA", "vethB"]


def test_docker_only_control_refuses_unrelated_helper(monkeypatch, bridge_controller):
    existing = SimpleNamespace(labels={"nika.lab_name": "another_lab"})
    client = SimpleNamespace(containers=SimpleNamespace(get=lambda _: existing))
    monkeypatch.setattr("nika.runtime.shared.containers.docker_client", lambda: client)
    bridge_controller.runtime.lab_name = "bridge"
    bridge_controller._docker_only = True
    with pytest.raises(RuntimeCapabilityError, match="Unrelated container"):
        bridge_controller.egress_dev("a", "eth1")


def test_partial_disconnect_restores_first_bridge_port(bridge_controller):
    changes = []

    def run(*args):
        if args[:4] == ("ip", "link", "set", "dev"):
            changes.append(args[-2:])
            if args[-2:] == ("vethB", "down"):
                raise RuntimeCapabilityError("port unavailable")
        return _BRIDGE_PORTS

    bridge_controller._command = run
    with pytest.raises(RuntimeCapabilityError, match="port unavailable"):
        bridge_controller.set_link_down("a", "eth1")
    assert changes == [("vethA", "down"), ("vethB", "down"), ("vethA", "up")]


def test_shared_lan_has_individual_ports_but_no_unique_egress(bridge_controller):
    lab = bridge_controller.runtime._net_env.lab
    lab.new_machine("c", image="base")
    lab.connect_machine_to_link("c", "wire")
    ports = (
        _BRIDGE_PORTS + "45: vethC@if44: <UP> master kt-aaaaaaaaaaaa link-netnsid 4\n"
    )
    bridge_controller._command = lambda *args: ports
    assert bridge_controller.attachment_dev("a", "eth1") == "vethA"
    with pytest.raises(RuntimeCapabilityError, match="two endpoints"):
        bridge_controller.egress_dev("a", "eth1")
    bridge_controller._command = lambda *args: _BRIDGE_PORTS
    with pytest.raises(RuntimeCapabilityError, match="bridge membership"):
        bridge_controller.attachment_dev("a", "eth1")
