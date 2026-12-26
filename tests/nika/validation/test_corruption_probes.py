"""Kernel egress matching for forwarding-corruption probes (no Docker)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nika.failures.forwarding_encapsulation_policy import corruption_probes as cp
from nika.failures.support import data_plane_probes as dp
from nika.runtime.spec import NodeRole

pytestmark = pytest.mark.unit


def _env(*, sonic: bool) -> SimpleNamespace:
    profile = "sonic" if sonic else "nokia_srlinux"
    cap = ("linux", "sonic" if sonic else "srl", "bgp")
    router_ports = ("eth1", "eth2") if sonic else ("e1-1", "e1-2")
    identities = {
        "leaf1": SimpleNamespace(role=NodeRole.ROUTER, capabilities=cap),
        "client1": SimpleNamespace(role=NodeRole.HOST, capabilities=("linux",)),
        "client2": SimpleNamespace(role=NodeRole.HOST, capabilities=("linux",)),
    }
    return SimpleNamespace(
        machine_identities=identities,
        inventory={
            "links": [
                {
                    "endpoint_a": {"device": "leaf1", "iface": router_ports[0]},
                    "endpoint_b": {"device": "client1", "iface": "eth1"},
                },
                {
                    "endpoint_a": {"device": "leaf1", "iface": router_ports[1]},
                    "endpoint_b": {"device": "client2", "iface": "eth1"},
                },
            ]
        },
        backend="containerlab",
        device_profile=profile,
        topo_size="s",
        lab=None,
    )


def _failure(net_env: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(
        runtime=SimpleNamespace(),
        net_env=net_env,
        scenario_name="min3clos",
    )


@pytest.mark.parametrize(
    ("sonic", "intf", "egress", "crossing_sender", "expected_sender"),
    [
        (True, "eth1", "Ethernet0", "client1", "client1"),
        (True, "eth1", "Ethernet0", "client2", "client2"),
        (True, "eth1", "Ethernet0", None, None),
        (True, "eth1", "Ethernet4", "client1", None),
        (True, "eth1", "eth0", None, None),
        (False, "e1-1", "eth0", None, "client1"),
    ],
)
def test_crossing_ends_matches_sonic_kernel_egress(
    monkeypatch, sonic, intf, egress, crossing_sender, expected_sender
) -> None:
    failure = _failure(_env(sonic=sonic))
    params = SimpleNamespace(forwarding_device="leaf1", intf_name=intf)
    declared = {"src": "client1", "dst": "10.0.2.2", "dst_host": "client2"}
    monkeypatch.setattr(cp, "probe_ends", lambda *_a, **_k: declared)

    def exec_command(_runtime, node, command, **kwargs):
        if "route get" in command:
            return f"{command.split()[-1]} via 10.0.1.1 dev {egress}"
        if command.startswith("traceroute"):
            return "1 10.0.1.1" if node == crossing_sender else "1 10.0.1.254"
        return ""

    monkeypatch.setattr(cp, "exec_or_empty", exec_command)
    monkeypatch.setattr(dp, "exec_or_empty", exec_command)
    monkeypatch.setattr(
        cp,
        "lab_addresses",
        lambda _rt: {
            "leaf1": [("eth1", "10.0.1.1/24")],
            "client1": [("eth1", "10.0.1.2/24")],
            "client2": [("eth1", "10.0.2.2/24")],
        },
    )
    ends = cp._crossing_ends(failure, params)
    if expected_sender == "client1":
        assert ends == declared
    elif expected_sender == "client2":
        assert ends == {"src": "client2", "dst": "10.0.1.2", "dst_host": "client1"}
    else:
        assert ends.get("error") == "no_end_host_path_leaves_the_device_port"
