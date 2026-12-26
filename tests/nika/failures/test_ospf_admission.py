"""OSPF diagnosis and control observations on connected areas."""

from types import SimpleNamespace

import pytest

from nika.failures.routing_control_plane import ospf_probes as probes
from nika.failures.routing_control_plane.ospf import OSPFAreaMisconfig
from nika.failures.routing_control_plane.ospf_duplicate_router_id import (
    OSPFDuplicateRouterId,
)
from nika.net_env.campus_lan.lab import CampusLan

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("profile", [None, "iosxr", "routeros"])
def test_duplicate_id_stays_in_the_connected_area(profile):
    problem = OSPFDuplicateRouterId.__new__(OSPFDuplicateRouterId)
    problem.net_env = CampusLan(device_profile=profile)
    for pod in (1, 2):
        host = f"router_dist_{pod}_1"
        resources = problem.root_cause_resources(problem.Params(host_name=host))
        assert [r.node for r in resources] == [host, f"router_core_{pod}"]
    if profile is None:
        problem.net_env = CampusLan(topo_size="m")
        resources = problem.root_cause_resources(
            problem.Params(host_name="router_dist_1_1")
        )
        assert resources[1].node == "router_dist_1_2"


def test_duplicate_id_with_transit_router_requires_stub_withdrawal(monkeypatch):
    problem = SimpleNamespace(
        net_env=SimpleNamespace(routers=["edge", "abr"]),
        root_cause_name="ospf_duplicate_router_id",
    )
    params = SimpleNamespace(host_name="edge")
    ids = {"edge": "10.0.0.1", "abr": "10.0.0.2"}
    routes = {"edge": set(), "abr": {"10.1.1.0/24"}}
    monkeypatch.setattr(probes, "_ospf_router_id", lambda _, r: ids[r])
    monkeypatch.setattr(probes, "_ospf_routes", lambda _, r: routes[r])
    monkeypatch.setattr(
        probes,
        "connected_routes",
        lambda _, r: {"10.1.1.0/24"} if r == "edge" else set(),
    )
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(
        probes,
        "time",
        SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _: None),
    )
    assert probes.ospf_stub_baseline(problem, params)[0]
    ids["edge"] = ids["abr"]
    assert not probes.ospf_stubs_withdrawn(problem, params)[0]
    routes["abr"].clear()
    ok, result = probes.ospf_stubs_withdrawn(problem, params)
    assert ok
    assert result["details"]["same_id_router"] == "abr"
    assert result["details"]["withdrawn_owner"] == "edge"


def test_timer_sham_observes_healthy_link_before_injection(monkeypatch):
    params = SimpleNamespace(host_name="edge", intf_name="eth0")
    problem = SimpleNamespace(
        root_cause_name="ospf_hello_interval_mismatch",
        runtime=None,
        _audit_ospf_cut_link={
            "host": "edge",
            "intf": "eth0",
            "src": "pc",
            "dst": "10.1.1.1",
            "destination_routes": {"core": ["10.1.1.0/24"]},
        },
        _timers=lambda *_: (10, 40),
        link_health=lambda _: {
            "core": {"full": True, "interface_up": True, "routes": ["10.1.1.0/24"]}
        },
    )
    clock = iter([0, 101])
    monkeypatch.setattr(probes, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(
        probes, "ping_stats", lambda *a, **kw: SimpleNamespace(loss_percent=0)
    )
    ok, result = probes.ospf_timer_mismatch(problem, params)
    assert not ok
    assert result["details"]["loss"] == 0
    assert not result["details"]["destination_routes_withdrawn"]


def test_frr_area_oracle_reads_the_matching_xr_port_and_other_adjacencies():
    problem = OSPFAreaMisconfig.__new__(OSPFAreaMisconfig)
    problem.net_env = CampusLan(device_profile="iosxr")
    _, local, peer = problem.oracle_playbook(
        problem.Params(host_name="router_dist_2_1")
    ).steps
    assert peer.tool == "iosxr_exec"

    def interface(name, area, adjacent):
        return f"{name} is up, line protocol is up\n  Internet Address 172.16.0.8/31, Area {area}, Process ID CORE\n  Neighbor Count is {adjacent}, Adjacent neighbor count is {adjacent}\n"

    for area, count, expected in [
        ("0.0.0.1", 1, False),
        ("0.0.0.1", 0, False),
        ("0.0.0.66", 0, True),
    ]:
        output = interface("eth0", area, count)
        saved = {local.save_as: output}
        assert local.expect(output) == (count == 0)
        assert peer.args(saved) == {
            "router_name": "router_core_2",
            "command": "show ospf interface",
        }
        other = interface("GigabitEthernet0/0/0/0", 0, 1)
        port = interface("GigabitEthernet0/0/0/2", 1, 0)
        assert peer.expect(other + port, saved) == expected
        assert not peer.expect(port, saved)
        assert not peer.expect(other + interface("Gi0/0/0/2", 1, 1), saved)
        assert not peer.expect(other + interface("Gi0/0/0/1", 1, 0), saved)
