"""The two eBGP deployments must pass the same startup and full checks."""

from types import SimpleNamespace

import pytest

from nika.net_env.iosxr_simple_bgp.lab import IosXrSimpleBGP
from nika.net_env.routeros_simple_bgp.lab import RouterOsSimpleBGP
from nika.platforms.routeros.common import CLI_COMMAND
from tests.support.net_env import (  # noqa: F401
    assert_verify_success,
    stub_verify_collection,
)


@pytest.mark.unit
@pytest.mark.usefixtures("stub_verify_collection")
@pytest.mark.parametrize(
    "lab, observations",
    [
        (
            IosXrSimpleBGP,
            {
                "/pkg/bin/xr_cli 'show ip interface brief'": "GigabitEthernet0/0/0/0 10.0.0.1 Up Up default",
                "/pkg/bin/xr_cli 'show bgp summary'": "193.10.11.2 4 2 10 12 5 0 0 00:02:15 3\n",
            },
        ),
        (
            RouterOsSimpleBGP,
            {
                CLI_COMMAND.format(
                    command="/interface print terse where name=ether2 running=yes"
                ): "0 R ether2\n",
                CLI_COMMAND.format(
                    command="/routing/bgp/session/print terse where established=yes"
                ): "0 name=to-peer remote.address=193.10.11.2\n",
            },
        ),
    ],
)
def test_bgp_verification(lab, observations):
    nodes = ["router1", "router2", "pc1", "pc2"]
    addresses = {"pc1": "195.11.14.2", "pc2": "200.1.1.2"}

    def execute(host, command, *, timeout):
        if command.startswith("ping -c 1"):
            return "1 received"
        if command == "ip -4 -o addr show dev eth0":
            return f"inet {addresses[host]}/24"
        if command == "ip route show default":
            return "default via 195.11.14.1 dev eth0"
        return observations[command]

    env = lab()
    env.runtime = SimpleNamespace(exec=execute, list_nodes=lambda: nodes)
    startup = env.startup_verify_lab()
    assert_verify_success(startup)
    assert "router1_iface_up" not in startup["checks"]
    full = env.verify_lab()
    assert_verify_success(full)
    assert full["checks"]["router1_iface_up"] and full["checks"]["pc2_ipv4"]

    nodes.remove("pc2")
    failed = env.verify_lab()
    assert not failed["verified"]
    assert not failed["checks"]["nodes_deployed"]
