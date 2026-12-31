"""Forwarding equivalence must account for resolved ECMP and route ownership."""

import json

import pytest

from nika.failures.forwarding_encapsulation_policy.rib_fib import (
    divergent_routes,
    rib_routes,
)

pytestmark = pytest.mark.unit


def test_resolved_ecmp_divergence_excludes_other_route_causes():
    prefix = "10.0.1.0/24"
    hops = [
        {"ip": "172.16.0.1", "interfaceName": "eth0", "active": True},
        {"ip": "172.16.0.3", "interfaceName": "eth1", "active": True},
    ]
    rib = rib_routes(
        json.dumps(
            {
                prefix: [
                    {
                        "protocol": "bgp",
                        "selected": True,
                        "table": 254,
                        "nexthops": [
                            {
                                "ip": "10.255.0.1",
                                "recursive": True,
                                "active": True,
                                "resolvedVia": hops,
                            }
                        ],
                    }
                ]
            }
        )
    )
    route = {
        "dst": prefix,
        "protocol": "bgp",
        "nhid": 11,
        "metric": 20,
        "nexthops": [
            {"gateway": h["ip"], "dev": h["interfaceName"]} for h in reversed(hops)
        ],
    }
    assert divergent_routes(rib, [route]) == {}
    stale = {
        "dst": prefix,
        "protocol": "bgp",
        "metric": 20,
        "gateway": "192.168.0.2",
        "dev": "eth2",
    }
    assert divergent_routes(rib, [stale])[prefix] == {
        "rib": [["172.16.0.1", "eth0"], ["172.16.0.3", "eth1"]],
        "fib": [["192.168.0.2", "eth2"]],
    }
    assert prefix in divergent_routes(rib, [])
    assert divergent_routes(rib, [{**stale, "protocol": "static"}]) == {}
    assert divergent_routes(rib, [{"dst": prefix, "protocol": "bgp", "nhid": 11}]) == {}
    assert divergent_routes(rib, [route, {**stale, "table": 100}]) == {}
    # Static, unselected, and unresolved routes do not supply a dynamic best path.
    for changes in ({"protocol": "static"}, {"selected": False}, {"nexthops": []}):
        assert (
            rib_routes(
                json.dumps(
                    {
                        prefix: [
                            {
                                "protocol": "bgp",
                                "selected": True,
                                "nexthops": hops,
                                **changes,
                            }
                        ]
                    }
                )
            )
            == {}
        )


def test_oracle_compares_a_live_prefix_even_when_no_endpoint_route_is_suspicious():
    import shlex
    import subprocess
    import sys

    from nika.failures.forwarding_encapsulation_policy.rib_fib import (
        RibFibInconsistency,
    )
    from nika.net_env.campus_lan.lab import CampusLan

    problem = RibFibInconsistency.__new__(RibFibInconsistency)
    problem.net_env = CampusLan()
    fib, rib = problem.oracle_playbook(
        problem.Params(host_name="router_dist_1_1")
    ).steps
    script = shlex.split(fib.args["command"])[-1]
    prefix = "10.200.0.0/24"
    transit = {
        "dst": prefix,
        "protocol": "ospf",
        "gateway": "172.16.0.6",
        "dev": "eth0",
    }
    stale = {**transit, "gateway": "10.1.1.10", "dev": "br0"}
    best = {
        "protocol": "ospf",
        "selected": True,
        "nexthops": [{"active": True, "ip": "172.16.0.6", "interfaceName": "eth0"}],
    }
    output = json.dumps({prefix: [best]})

    def evidence(rows, response=output):
        observed = subprocess.check_output(
            [sys.executable, "-c", script], input=json.dumps(rows), text=True
        )
        saved = {fib.save_as: observed}
        command = rib.args(saved)["command"]
        assert "show ip route" in command
        if rows:
            assert prefix in command
        return rib.expect(response, saved)

    assert not evidence([])
    assert not evidence([transit])
    assert not evidence([{**transit, "gateway": "172.16.0.4"}])
    assert evidence([{**transit, "dst": "10.1.0.0/24"}, stale])
    assert not evidence([stale], json.dumps({"10.2.0.0/24": [best]}))
    assert not evidence([stale], json.dumps({prefix: [{**best, "protocol": "bgp"}]}))
