"""A spoofed option must not expose the healthy lease database."""

import pytest

from nika.failures.security import dhcp
from nika.service.lab.semantic_mixin import DHCPD_READY, SemanticOpsMixin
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
        def exec_cmd(self, node, command, timeout=10):
            calls.append((node, command))
            return "DHCPD_READY" if command == DHCPD_READY else ""

        exec = exec_cmd

        def get_host_ip(self, *args, **kwargs):
            return "10.1.1.2/24"

        def list_dhcp_client_nodes(self):
            return ["client"]

    calls = []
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
