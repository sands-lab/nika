"""Blackhole injection selects a prefix carrying a declared endpoint."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nika.failures.forwarding_encapsulation_policy.static_route import (
    StaticBlackHole,
    StaticBlackHoleParams,
)
from nika.runtime.spec import NodeIdentity, NodeRole

pytestmark = pytest.mark.unit


def test_blackhole_selects_most_specific_remote_endpoint_prefix(monkeypatch):
    monkeypatch.setattr(StaticBlackHole, "init_runtime", lambda *args, **kwargs: None)
    failure = StaticBlackHole("dc_clos")
    failure.net_env = SimpleNamespace(
        hosts=[],
        servers={},
        machine_identities={
            "local": NodeIdentity(NodeRole.INFRASTRUCTURE, reachability_target=True),
            "remote": NodeIdentity(NodeRole.INFRASTRUCTURE, reachability_target=True),
        },
    )
    failure.runtime = SimpleNamespace(
        backend="kathara",
        get_connected_devices=lambda _: ["local"],
        get_host_ip=lambda host, **_: {
            "local": "201.1.1.2/24",
            "remote": "201.2.1.2/24",
        }[host],
        exec=Mock(
            return_value="101.0.0.0/8 via 10.0.0.1\n201.0.0.0/8 via 10.0.0.1\n201.2.1.0/24 via 10.0.0.1\n"
        ),
    )
    monkeypatch.setattr(
        "nika.failures.forwarding_encapsulation_policy.static_route.native_fault_ops",
        lambda *_: None,
    )
    params = StaticBlackHoleParams(host_name="router")
    assert failure.attached_hosts(params) == ["local"]
    assert failure.blackhole_network(params) == "201.2.1.0/24"


class _Router:
    """Kernel routes for one prefix; the daemon reinstalls its best path."""

    def __init__(self, tables, daemon_route):
        self.tables = tables
        self.daemon_route = daemon_route

    def exec(self, _host, command):
        table = command.split(" table ")[1].split()[0]
        if command.startswith("ip route del blackhole"):
            self.tables[table] = [self.daemon_route] if self.daemon_route else []
        elif command.startswith("ip route replace "):
            route = command.removeprefix("ip route replace ")
            self.tables[table].append(route.removesuffix(f" table {table}"))
        return "\n".join(self.tables[table])


@pytest.mark.parametrize(
    ("saved", "daemon_route", "verified"),
    [
        # BGP moved to its preferred path while the blackhole hid the route.
        (
            "10.0.10.0/24 nhid 92 via 172.30.0.13 dev wg_hq_b proto bgp metric 20",
            "10.0.10.0/24 nhid 47 via 172.30.0.9 dev wg_hq proto bgp metric 20",
            True,
        ),
        # The protocol that owned the prefix did not install it again.
        (
            "10.0.10.0/24 nhid 92 via 172.30.0.13 dev wg_hq_b proto bgp metric 20",
            None,
            False,
        ),
    ],
)
def test_blackhole_recovery_accepts_the_daemons_current_route(
    monkeypatch, saved, daemon_route, verified
):
    monkeypatch.setattr(StaticBlackHole, "init_runtime", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "nika.failures.forwarding_encapsulation_policy.static_route.wait_until",
        lambda predicate, *_args, **_kwargs: predicate(),
    )
    failure = StaticBlackHole("enterprise_branch")
    failure.runtime = _Router(
        {"main": ["blackhole 10.0.10.0/24"]}, daemon_route=daemon_route
    )
    failure._blackhole_network = "10.0.10.0/24"
    failure._original_routes = {"main": [saved]}
    result = failure.recover_fault(StaticBlackHoleParams(host_name="br1_edge"))
    assert result["verified"] is verified
    assert "blackhole 10.0.10.0/24" not in failure.runtime.tables["main"]


def test_blackhole_recovery_restores_a_static_route_exactly(monkeypatch):
    monkeypatch.setattr(StaticBlackHole, "init_runtime", lambda *args, **kwargs: None)
    failure = StaticBlackHole("dc_clos")
    failure.runtime = _Router({"main": ["blackhole 10.0.10.0/24"]}, daemon_route=None)
    failure._blackhole_network = "10.0.10.0/24"
    failure._original_routes = {"main": ["10.0.10.0/24 via 10.0.0.1 dev eth0"]}
    result = failure.recover_fault(StaticBlackHoleParams(host_name="r1"))
    assert result["verified"] is True
    assert failure.runtime.tables["main"] == ["10.0.10.0/24 via 10.0.0.1 dev eth0"]


@pytest.mark.parametrize("protocol", ["ospf", "isis"])
def test_blackhole_uses_installed_access_route_when_bgp_only_carries_services(
    monkeypatch, protocol
):
    from nika.runtime.base import RuntimeCapabilityError

    monkeypatch.setattr(StaticBlackHole, "init_runtime", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "nika.failures.forwarding_encapsulation_policy.static_route.native_fault_ops",
        lambda *_: None,
    )
    problem = StaticBlackHole("isp_geant_ebgp_rpki")
    addresses = {
        "pc_at1_at": "10.254.0.2/30",
        "pc_be1_be": "10.254.0.6/30",
        "pc_ch1_ch": "10.254.0.10/30",
    }
    problem.net_env = SimpleNamespace(
        hosts=list(addresses),
        servers={},
        machine_identities={},
        inventory={"igp": protocol},
    )
    service = "198.51.100.0/24 via 10.255.0.2 proto bgp"
    access = f"10.254.0.8/30 nhid 4 via 10.0.0.1 dev eth0 proto {protocol}"
    problem.runtime = SimpleNamespace(
        backend="kathara",
        get_connected_devices=lambda _: ["pc_at1_at"],
        get_host_ip=lambda host, **_: addresses[host],
        exec=Mock(side_effect=[service, access, service, ""]),
    )
    params = StaticBlackHoleParams(host_name="at1_at")
    assert problem.blackhole_network(params) == "10.254.0.8/30"
    assert f"proto {protocol}" in problem.runtime.exec.call_args.args[1]
    with pytest.raises(RuntimeCapabilityError, match="No learned route"):
        problem.blackhole_network(params)
