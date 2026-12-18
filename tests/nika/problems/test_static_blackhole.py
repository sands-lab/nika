"""Blackhole injection selects a prefix carrying a declared endpoint."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nika.problems.forwarding_encapsulation_policy.static_route import (
    StaticBlackHole,
    StaticBlackHoleParams,
)
from nika.runtime.spec import NodeIdentity, NodeRole

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("release", "expected"),
    [
        ("0.2.0", "101.0.0.0/8"),
        ("0.3.0", "201.2.1.0/24"),
        (None, "201.2.1.0/24"),
    ],
)
def test_blackhole_selects_the_release_prefix(monkeypatch, release, expected):
    monkeypatch.setattr(StaticBlackHole, "init_runtime", lambda *args, **kwargs: None)
    problem = StaticBlackHole("dc_clos", environment_release=release)
    problem.net_env = SimpleNamespace(
        hosts=[],
        servers={},
        machine_identities={
            "local": NodeIdentity(NodeRole.INFRASTRUCTURE, reachability_target=True),
            "remote": NodeIdentity(NodeRole.INFRASTRUCTURE, reachability_target=True),
        },
    )
    problem.runtime = SimpleNamespace(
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
        "nika.problems.forwarding_encapsulation_policy.static_route.native_fault_ops",
        lambda *_: None,
    )
    params = StaticBlackHoleParams(host_name="router")
    assert problem.attached_hosts(params) == ["local"]
    assert problem.blackhole_network(params) == expected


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
        "nika.problems.forwarding_encapsulation_policy.static_route.wait_until",
        lambda predicate, *_args, **_kwargs: predicate(),
    )
    problem = StaticBlackHole("enterprise_branch")
    problem.runtime = _Router(
        {"main": ["blackhole 10.0.10.0/24"]}, daemon_route=daemon_route
    )
    problem._blackhole_network = "10.0.10.0/24"
    problem._original_routes = {"main": [saved]}
    result = problem.recover_fault(StaticBlackHoleParams(host_name="br1_edge"))
    assert result["verified"] is verified
    assert "blackhole 10.0.10.0/24" not in problem.runtime.tables["main"]


def test_blackhole_recovery_restores_a_static_route_exactly(monkeypatch):
    monkeypatch.setattr(StaticBlackHole, "init_runtime", lambda *args, **kwargs: None)
    problem = StaticBlackHole("dc_clos")
    problem.runtime = _Router({"main": ["blackhole 10.0.10.0/24"]}, daemon_route=None)
    problem._blackhole_network = "10.0.10.0/24"
    problem._original_routes = {"main": ["10.0.10.0/24 via 10.0.0.1 dev eth0"]}
    result = problem.recover_fault(StaticBlackHoleParams(host_name="r1"))
    assert result["verified"] is True
    assert problem.runtime.tables["main"] == ["10.0.10.0/24 via 10.0.0.1 dev eth0"]


@pytest.mark.parametrize("protocol", ["ospf", "isis"])
def test_blackhole_uses_installed_access_route_when_bgp_only_carries_services(
    monkeypatch, protocol
):
    from nika.runtime.base import RuntimeCapabilityError

    monkeypatch.setattr(StaticBlackHole, "init_runtime", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "nika.problems.forwarding_encapsulation_policy.static_route.native_fault_ops",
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
