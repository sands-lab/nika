"""RTBH activation requires a target-prefix discard route in the kernel."""

import json
from types import SimpleNamespace

import pytest

from nika.failures.routing_control_plane.bgp.blackhole_community_leak import (
    BGPBlackholeCommunityLeak,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "routes,expected",
    [
        ([], False),
        ([{"dst": "192.0.2.1", "type": "blackhole"}], False),
        ([{"dst": "198.51.100.0/24", "gateway": "192.0.2.1"}], False),
        ([{"dst": "198.51.100.0/24", "type": "blackhole"}], True),
        ([{"dst": "198.51.100.0/24", "type": "unicast"}], False),
    ],
)
def test_inactive_rib_does_not_prove_forwarding(routes, expected) -> None:
    def execute(node, command):
        if command.startswith("ip -j"):
            return json.dumps(routes)
        return (
            'Routing entry for 198.51.100.0/24\n Known via "bgp"\n'
            " 192.0.2.1 inactive, weight 1\n"
        )

    failure = SimpleNamespace(runtime=SimpleNamespace(exec=execute))
    assert (
        BGPBlackholeCommunityLeak._rtbh_forwarding_active(
            failure, "provider", "198.51.100.0/24", "192.0.2.1"
        )
        is expected
    )


def test_invalid_kernel_output_is_not_active() -> None:
    failure = SimpleNamespace(runtime=SimpleNamespace(exec=lambda *args: "[TIMEOUT]"))
    assert not BGPBlackholeCommunityLeak._rtbh_forwarding_active(
        failure, "provider", "198.51.100.0/24", "192.0.2.1"
    )
