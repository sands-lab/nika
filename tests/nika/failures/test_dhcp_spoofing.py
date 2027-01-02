"""A spoofed option must not expose the healthy lease database."""

import pytest

from nika.failures.security import dhcp
from nika.service.lab.semantic_mixin import (
    DHCPD_READY,
    SYSTEMCTL_TIMEOUT_SEC,
    SemanticOpsMixin,
)
from tests.support.net_env import target_topology

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "problem,params",
    [
        (dhcp.DHCPSpoofedGateway, dhcp.DHCPSpoofedGatewayParams),
        (dhcp.DHCPSpoofedDNS, dhcp.DHCPSpoofedDNSParams),
        (dhcp.DHCPSpoofedSubnet, dhcp.DHCPSpoofedSubnetParams),
    ],
)
def test_spoofed_option_cleans_restart_backup(monkeypatch, problem, params):
    class Runtime(SemanticOpsMixin):
        def exec_cmd(self, node, command, timeout=None):
            calls.append((node, command))
            if timeout is not None:
                timeouts[(node, command)] = timeout
            return "DHCPD_READY" if command == DHCPD_READY else ""

        exec = exec_cmd

        def get_host_ip(self, *args, **kwargs):
            return "10.1.1.2/24"

        def list_dhcp_client_nodes(self):
            return ["client"]

    calls = []
    timeouts = {}
    monkeypatch.setattr(dhcp.DHCPRecovery, "capture", lambda *_: None)
    fault = problem(None)
    fault.runtime = Runtime()
    options = {"wrong_dns": "192.0.2.1"} if problem is dhcp.DHCPSpoofedDNS else {}
    fault.inject_fault(params(host_name="server", host_name_2="client", **options))
    restart = ("server", "systemctl restart isc-dhcp-server")
    cleanup = ("server", "rm -f /var/lib/dhcp/dhcpd.leases~")
    ready = ("server", DHCPD_READY)
    assert calls.count(restart) == 1
    assert calls.index(restart) < calls.index(ready) < calls.index(cleanup)
    if problem is dhcp.DHCPSpoofedSubnet:
        assert timeouts[restart] == SYSTEMCTL_TIMEOUT_SEC


@pytest.mark.parametrize(
    "profile,tool,output",
    [
        (
            "routeros",
            "routeros_exec",
            "0 address=10.1.1.1/24 network=10.1.1.0 interface=br0",
        ),
        ("iosxr", "iosxr_exec", "  Internet address is 10.1.1.1/24"),
        ("frr", "exec_shell", "1: br0    inet 10.1.1.1/24 scope global br0"),
    ],
)
def test_gateway_oracle_requires_observed_router_ownership(profile, tool, output):
    from types import SimpleNamespace

    from nika.runtime.spec import NodeIdentity, NodeRole

    fault = dhcp.DHCPSpoofedGateway(None)
    fault.net_env = SimpleNamespace(
        routers=["router"],
        _target_topology=target_topology([("lan", ("client:eth0", "router:eth0"))]),
        machine_identities={"router": NodeIdentity(NodeRole.ROUTER, (profile,))},
    )
    params = dhcp.DHCPSpoofedGatewayParams(host_name="server", host_name_2="client")
    client, probe, owner, server = fault.oracle_playbook(params).steps
    assert all(step.evidence for step in (client, probe, owner, server))
    assert owner.tool == tool
    if profile == "routeros":
        assert owner.args == {
            "router_name": "router",
            "command": "/ip/address/print terse",
        }

    def observation(gateway):
        return f"1: eth0 inet 10.1.1.10/24\ndefault via {gateway} dev eth0\n  option routers {gateway};"

    healthy = {client.save_as: observation("10.1.1.1")}
    injected = {client.save_as: observation("10.1.1.254")}
    assert not probe.expect(
        "2 packets transmitted, 2 received, 0% packet loss\n10.1.1.1 dev eth0 lladdr 8e:a0:1b:3e:c4:77 REACHABLE"
    )
    assert not owner.expect(output, healthy)
    assert probe.expect(
        "2 packets transmitted, 0 received, 100% packet loss\n10.1.1.254 dev eth0 INCOMPLETE"
    )
    assert owner.expect(output, injected)
    assert not owner.expect("", injected)
    assert not owner.expect(output.replace("10.1.1.", "10.2.2."), injected)
    assert not owner.expect(
        output + "\n" + output.replace(".1/24", ".254/24"), injected
    )
    assert not owner.expect(output, {})
    assert not owner.expect(
        output,
        {
            "client": observation("10.1.1.254").replace(
                "routers 10.1.1.254", "routers 10.1.1.1"
            )
        },
    )


def test_dhcp_spoofed_gateway_probes_control_before_remote_and_retries_rebind(
    monkeypatch,
):
    from types import SimpleNamespace

    from nika.failures.support import dhcp_probes

    baseline = {
        "client": "pc_1",
        "state": {
            "address": "10.1.1.10/24",
            "gateway": "10.1.1.1",
            "dns": ["10.200.0.2"],
        },
    }
    sleeps: list[float] = []
    monkeypatch.setattr(dhcp_probes.time, "sleep", lambda sec: sleeps.append(sec))

    # 1) Order check + healthy sham returns False immediately on attempt 1.
    ping_order: list[str] = []

    def fake_ping(_rt, _client, ip):
        ping_order.append(ip)
        return 2

    monkeypatch.setattr(dhcp_probes, "_ping", fake_ping)
    monkeypatch.setattr(
        dhcp_probes,
        "_observe",
        lambda _p, _params: (
            baseline,
            {
                "client": "pc_1",
                "baseline_state": baseline["state"],
                "state": dict(baseline["state"]),
            },
        ),
    )
    problem = SimpleNamespace(
        root_cause_name="dhcp_spoofed_gateway",
        runtime=object(),
        audit_state={"dhcp_baseline": baseline},
    )
    ok, _res = dhcp_probes.dhcp_spoofed_gateway(problem, SimpleNamespace())
    assert ok is False
    assert ping_order == ["10.1.1.1", "10.200.0.2"]
    assert sleeps == []

    # 2) Unleased state during rebind retries up to 3 times and passes once rebound.
    spoofed = {
        "address": "10.1.1.10/24",
        "gateway": "10.1.1.254",
        "dns": ["10.200.0.2"],
    }
    unleased = {"address": None, "gateway": None, "dns": ["10.200.0.2"]}
    states = iter([unleased, unleased, spoofed])
    monkeypatch.setattr(
        dhcp_probes,
        "_observe",
        lambda _p, _params: (
            baseline,
            {
                "client": "pc_1",
                "baseline_state": baseline["state"],
                "state": next(states),
            },
        ),
    )
    ping_order.clear()
    monkeypatch.setattr(
        dhcp_probes,
        "_ping",
        lambda _rt, _client, ip: (
            ping_order.append(ip) or (2 if ip == "10.1.1.1" else 0)
        ),
    )
    ok, res = dhcp_probes.dhcp_spoofed_gateway(problem, SimpleNamespace())
    assert ok is True
    assert sleeps == [3.0, 3.0]
    assert ping_order == ["10.1.1.1", "10.200.0.2"]
    assert res["details"]["control_ok"] is True

    # 3) control == 0 caused by lease flush during ping retries and passes after rebind.
    sleeps.clear()
    ping_order.clear()
    monkeypatch.setattr(
        dhcp_probes,
        "_observe",
        lambda _p, _params: (
            baseline,
            {
                "client": "pc_1",
                "baseline_state": baseline["state"],
                "state": dict(spoofed),
            },
        ),
    )
    control_replies = iter([0, 2])
    monkeypatch.setattr(
        dhcp_probes,
        "_ping",
        lambda _rt, _client, ip: (
            ping_order.append(ip) or (next(control_replies) if ip == "10.1.1.1" else 0)
        ),
    )
    monkeypatch.setattr(dhcp_probes, "_client_state", lambda _rt, _c: dict(unleased))
    ok, _res = dhcp_probes.dhcp_spoofed_gateway(problem, SimpleNamespace())
    assert ok is True
    assert sleeps == [3.0]
    assert ping_order == ["10.1.1.1", "10.1.1.1", "10.200.0.2"]

    # 4) control == 0 while still leased does NOT retry.
    sleeps.clear()
    ping_order.clear()
    monkeypatch.setattr(
        dhcp_probes,
        "_ping",
        lambda _rt, _client, ip: ping_order.append(ip) or 0,
    )
    monkeypatch.setattr(dhcp_probes, "_client_state", lambda _rt, _c: dict(spoofed))
    ok, res = dhcp_probes.dhcp_spoofed_gateway(problem, SimpleNamespace())
    assert ok is False
    assert sleeps == []
    assert ping_order == ["10.1.1.1", "10.200.0.2"]
    assert res["details"]["control_ok"] is False


def test_dhcp_spoofed_subnet_retries_rebind(monkeypatch) -> None:
    from types import SimpleNamespace

    from nika.failures.support import dhcp_probes

    baseline = {
        "client": "pc_1",
        "state": {
            "address": "10.1.1.10/24",
            "gateway": "10.1.1.1",
            "dns": ["10.200.0.2"],
        },
    }
    unleased = {"address": None, "gateway": None, "dns": ["10.200.0.2"]}
    spoofed = {"address": "10.1.1.10/30", "gateway": None, "dns": ["10.200.0.2"]}
    sleeps: list[float] = []
    monkeypatch.setattr(dhcp_probes.time, "sleep", sleeps.append)
    problem = SimpleNamespace(
        runtime=object(),
        root_cause_name="dhcp_spoofed_subnet",
        audit_state={"dhcp_baseline": baseline},
    )

    states = iter([unleased, unleased, spoofed])
    monkeypatch.setattr(
        dhcp_probes,
        "_observe",
        lambda _p, _params: (
            baseline,
            {
                "client": "pc_1",
                "baseline_state": baseline["state"],
                "state": dict(next(states)),
            },
        ),
    )
    monkeypatch.setattr(dhcp_probes, "_ping", lambda _rt, _client, _ip: 0)
    ok, res = dhcp_probes.dhcp_spoofed_subnet(problem, SimpleNamespace())
    assert ok is True
    assert sleeps == [3.0, 3.0]
    assert res["details"]["address_changed"] is True
    assert res["details"]["gateway_replies"] == 0

    # Remains unleased past retry budget -> fail without false positive.
    sleeps.clear()
    monkeypatch.setattr(
        dhcp_probes,
        "_observe",
        lambda _p, _params: (
            baseline,
            {
                "client": "pc_1",
                "baseline_state": baseline["state"],
                "state": dict(unleased),
            },
        ),
    )
    ok, res = dhcp_probes.dhcp_spoofed_subnet(problem, SimpleNamespace())
    assert ok is False
    assert len(sleeps) == dhcp_probes._GATEWAY_REBIND_RETRIES
    assert res["details"]["address_changed"] is False
