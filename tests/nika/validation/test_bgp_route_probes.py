"""BGP audit reads distinguish missing routes from failed observations."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nika.failures.routing_control_plane import bgp_route_probes as probes
from nika.failures.security import bgp_probes as hijack_probes
from nika.failures.support import bgp_routes

pytestmark = pytest.mark.unit


def _failure(profile, output):
    return SimpleNamespace(
        net_env=SimpleNamespace(
            machine_identities={
                node: SimpleNamespace(capabilities=(profile, "bgp"))
                for node in ("origin", "observer")
            }
        ),
        runtime=SimpleNamespace(exec=Mock(return_value=output)),
        root_cause_name="test",
    )


@pytest.mark.parametrize("profile", ["frr", "iosxr", "routeros"])
@pytest.mark.parametrize(
    "output", ["", "[TIMEOUT]", "% Invalid input", "bad command name"]
)
def test_failed_route_reads_are_unreadable(profile, output):
    failure = _failure(profile, output)
    assert bgp_routes.prefix_paths(failure, "observer", "203.0.113.0/24") is None
    assert bgp_routes.bgp_table(failure, "observer") is None
    assert bgp_routes.local_asn(failure, "observer") is None


@pytest.mark.parametrize(
    "observer,neighbors,healthy",
    [
        ("unreadable", None, False),
        ("pod:controller/metallb-system/speaker-abc", None, False),
        ("pod:controller/metallb-system/speaker-abc", {}, True),
    ],
)
def test_only_a_pod_without_bgp_sessions_can_be_ignored(
    monkeypatch, observer, neighbors, healthy
):
    failure = _failure("frr", "")
    params = SimpleNamespace(host_name="origin", symptom_host=None, prefix=None)
    monkeypatch.setattr(probes, "bgp_speakers_of", lambda *_: ["observer", observer])
    monkeypatch.setattr(probes, "bgp_neighbors", lambda *_: neighbors)
    monkeypatch.setattr(probes, "router_addresses", lambda *_: {"192.0.2.1"})
    monkeypatch.setattr(probes, "local_asn", lambda *_: 65001)
    monkeypatch.setattr(
        probes,
        "_advertised_by",
        lambda _, node, *args: ["203.0.113.0/24"] if node == "observer" else None,
    )
    ok, details = probes.advertisement_baseline(failure, params)
    assert ok is healthy
    if not healthy:
        assert details["errors"] == [f"bgp_query_failed_on_{observer}"]
        assert failure._audit_advertised is None
        assert not probes.advertisement_withdrawn(failure, params)[0]


def test_metallb_routes_are_read_in_the_frr_pod_container():
    import json

    failure = _failure("frr", "")
    failure.runtime.lab_api = SimpleNamespace(
        kubectl=Mock(
            return_value=SimpleNamespace(
                stdout=json.dumps(
                    {
                        "routes": {
                            "203.0.113.0/24": [{"path": "65001", "bestpath": True}]
                        }
                    }
                )
            )
        )
    )
    router = "pod:controller/metallb-system/speaker-abc"
    table = bgp_routes.bgp_table(failure, router)
    assert table["203.0.113.0/24"][0]["aspath"] == "65001"
    failure.runtime.lab_api.kubectl.assert_called_once_with(
        "controller",
        "exec -n metallb-system speaker-abc -c frr -- vtysh -c 'show bgp ipv4 unicast json'",
        check=False,
    )
    failure.runtime.exec.assert_not_called()
    failure.runtime.lab_api.kubectl.return_value.stdout = "{}"
    assert probes._advertised_by(failure, router, {"192.0.2.1"}, 65001) == []
    failure.runtime.lab_api.kubectl.return_value.stdout = "[TIMEOUT]"
    assert bgp_routes.bgp_table(failure, router) is None


def test_unreadable_withdrawal_is_not_a_lost_route():
    failure = _failure("routeros", "failure: command failed")
    failure._audit_advertised = {
        "host": "origin",
        "addresses": ["192.0.2.1"],
        "asn": 65001,
        "seen": {"observer": ["203.0.113.0/24"]},
    }
    ok, result = probes.advertisement_withdrawn(
        failure, SimpleNamespace(host_name="origin", symptom_host=None)
    )
    assert not ok
    assert result["details"]["errors"] == ["bgp_query_failed_on_observer"]


def test_network_withdrawal_does_not_require_redistributed_loopbacks_to_disappear(
    monkeypatch,
):
    failure = _failure("frr", "")
    params = SimpleNamespace(host_name="origin", symptom_host="observer", prefix=None)
    failure.withdrawal_prefixes = lambda _: {"203.0.113.0/24"}
    monkeypatch.setattr(probes, "router_addresses", lambda *_: {"192.0.2.1"})
    monkeypatch.setattr(probes, "local_asn", lambda *_: 65001)
    learned = ["192.0.2.1/32", "203.0.113.0/24"]
    monkeypatch.setattr(probes, "_advertised_by", lambda *_: learned)
    assert probes.advertisement_baseline(failure, params)[0]
    assert failure._audit_advertised["seen"] == {"observer": ["203.0.113.0/24"]}
    learned[:] = ["192.0.2.1/32"]
    assert probes.advertisement_withdrawn(failure, params)[0]


def test_unreadable_hijacker_identity_is_not_a_healthy_baseline(monkeypatch):
    failure = _failure("iosxr", "")
    failure.runtime.list_nodes = lambda: []
    params = SimpleNamespace(
        host_name="origin",
        symptom_host="observer",
        target_network="203.0.113.0/24",
        observer_host=None,
    )
    monkeypatch.setattr(hijack_probes, "router_addresses", lambda *_: {"192.0.2.1"})
    monkeypatch.setattr(hijack_probes, "prefix_paths", lambda *_: [])
    ok, reading = hijack_probes.hijack_baseline(failure, params)
    assert not ok
    assert reading["error"] == "bgp_query_failed_on_origin"


def test_unreadable_rpki_observer_is_not_rejection():
    failure = _failure("routeros", "failure: command failed")
    failure._rpki_bgp_inventory = lambda: {
        "leaker_asn": 65001,
        "rov_observer": "origin",
        "non_rov_observer": "observer",
        "leak_prefixes": ["203.0.113.0/24"],
    }
    assert not probes.rpki_leak_baseline(failure, None)[0]
    ok, result = probes.rpki_leak_split(failure, None)
    assert not ok
    assert result["details"]["error"] == "bgp_query_failed_on_observer"


def test_srl_hijack_uses_best_path_origin_beyond_a_transit_next_hop(monkeypatch):
    import json

    failure = _failure("nokia_srlinux", "")
    failure.runtime.list_nodes = lambda: []
    attrs = {
        "index": "42",
        "next-hop": "192.0.2.1",
        "as-path": {
            "segment": [
                {"as-path-index": 1, "type": "as-sequence", "member": [65001, 65003]}
            ]
        },
    }
    rib = {
        "attr-sets": {"attr-set": [attrs]},
        "afi-safi": [
            {
                "afi-safi-name": "srl_nokia-common:ipv4-unicast",
                "ipv4-unicast": {
                    "local-rib": {
                        "route": [
                            {
                                "prefix": "203.0.113.0/24",
                                "attr-id": "42",
                                "best-route": True,
                            }
                        ]
                    }
                },
            }
        ],
    }
    failure.runtime.lab_api = SimpleNamespace(
        srl_exec_cli=lambda *_: json.dumps(
            {"network-instance": [{"name": "default", "bgp-rib": rib}]}
        ),
        srl_get_bgp_as=lambda node: 65001 if node == "origin" else 65002,
    )
    params = SimpleNamespace(
        host_name="origin",
        symptom_host="observer",
        target_network="203.0.113.0/24",
        observer_host=None,
        probe_dst_ip="203.0.113.1",
    )
    monkeypatch.setattr(hijack_probes, "router_addresses", lambda *_: {"192.0.2.1"})
    # Forwarding through the hijacker does not prove it originated the route.
    reading = hijack_probes._hijack_reading(failure, params)
    assert reading["best_via_hijacker"] is False
    attrs["as-path"]["segment"][0]["member"] = [65001]
    assert hijack_probes._hijack_reading(failure, params)["best_via_hijacker"] is True
    rib["afi-safi"][0]["ipv4-unicast"]["local-rib"]["route"][0]["best-route"] = False
    assert hijack_probes._hijack_reading(failure, params)["best_via_hijacker"] is False
    failure.runtime.lab_api.srl_exec_cli = lambda *_: "Parsing error"
    ok, reading = hijack_probes.hijack_baseline(failure, params)
    assert not ok
    assert reading["error"] == "bgp_query_failed_on_observer"


@pytest.mark.parametrize("profile", ["frr", "sonic"])
def test_frr_platform_route_reads_preserve_origin_and_best_path(profile):
    import json

    prefix = "203.0.113.0/24"
    hop = {"ip": "192.0.2.1"}
    failure = _failure(
        profile,
        json.dumps(
            {
                "paths": [
                    {
                        "aspath": {"string": "65003"},
                        "bestpath": {"overall": True},
                        "nexthops": [hop],
                    }
                ]
            }
        ),
    )
    assert bgp_routes.prefix_paths(failure, "observer", prefix) == [
        {
            "aspath": "65003",
            "best": True,
            "nexthops": ["192.0.2.1"],
            "originator": None,
            "peer_router_id": None,
        }
    ]
    failure.runtime.exec.return_value = json.dumps(
        {"routes": {prefix: [{"path": "65003", "bestpath": True, "nexthops": [hop]}]}}
    )
    assert bgp_routes.bgp_table(failure, "observer")[prefix][0]["aspath"] == "65003"
    assert bgp_routes.bgp_table(failure, "observer")[prefix][0]["best"]


@pytest.mark.parametrize("profile", ["frr", "sonic"])
def test_bgp_observers_are_read_when_igps_are_not_running(profile):
    import json

    from nika.failures.support.routing_adjacencies import read_view

    failure = _failure(profile, "")
    failure.runtime.backend = "containerlab" if profile == "sonic" else "kathara"
    failure.runtime.exec.side_effect = lambda _, cmd, **kwargs: (
        json.dumps({"default": {"192.0.2.1": {"bgpState": "Established"}}})
        if "show bgp" in cmd
        else ""
    )
    plan = {
        "host_addresses": ["192.0.2.1"],
        "facing": {},
        "ospf": ["observer"],
        "isis": ["observer"],
        "bgp": ["observer"],
    }
    states, _, _ = read_view(failure, "origin", plan)
    assert states == {"bgp|observer|192.0.2.1": "Established"}
