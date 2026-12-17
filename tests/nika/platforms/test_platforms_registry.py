"""Unit tests for the unified ``nika.platforms`` registry and FRR/SR Linux providers."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nika.platforms import (
    node_platform,
    platform_fault_ops,
    platform_image,
)
from nika.platforms.frr import FrrFaultOps
from nika.platforms.srlinux import SrLinuxFaultOps
from nika.utils.errors import RuntimeCapabilityError

pytestmark = pytest.mark.unit


def test_platform_image_rejects_frr_without_static_vendor_image() -> None:
    with pytest.raises(ValueError, match="static vendor image"):
        platform_image("frr")


def test_platform_fault_ops_resolves_frr_and_srlinux() -> None:
    frr_env = SimpleNamespace(
        backend="kathara",
        machine_identities={"r1": SimpleNamespace(capabilities=("frr", "bgp"))},
    )
    srl_env = SimpleNamespace(
        backend="containerlab",
        machine_identities={
            "leaf1": SimpleNamespace(capabilities=("bgp", "linux", "nokia_srlinux"))
        },
    )
    frr_failure = SimpleNamespace(net_env=frr_env, runtime=SimpleNamespace())
    srl_failure = SimpleNamespace(net_env=srl_env, runtime=SimpleNamespace())

    assert node_platform(frr_env, "r1").profile == "frr"
    assert node_platform(srl_env, "leaf1").profile == "nokia_srlinux"

    # Unified 5-platform dispatch returns FrrFaultOps / SrLinuxFaultOps.
    frr_ops = platform_fault_ops(frr_failure, "r1", "set_bgp_password")
    srl_ops = platform_fault_ops(srl_failure, "leaf1", "set_bgp_password")
    assert isinstance(frr_ops, FrrFaultOps)
    assert isinstance(srl_ops, SrLinuxFaultOps)

    with pytest.raises(RuntimeCapabilityError, match="not supported on nokia_srlinux"):
        platform_fault_ops(srl_failure, "leaf1", "enable_bgp_ttl_security")


def test_frr_fault_ops_bgp_ospf_and_isis() -> None:
    running_config = (
        "router bgp 65001\n"
        " neighbor 10.0.0.2 remote-as 65002\n"
        " neighbor 10.0.0.2 ttl-security hops 1\n"
        "!\n"
        "router isis CORE\n"
        " is-type level-2-only\n"
        "!\n"
        "interface eth0\n"
        " ip router isis CORE\n"
        "!\n"
    )
    recorded: list[str] = []

    def execute(node: str, command: str, **kwargs):
        assert node == "r1"
        recorded.append(command)
        if "show bgp neighbors json" in command:
            return json.dumps({"10.0.0.2": {"bgpState": "Established"}})
        if "show bgp summary json" in command:
            return json.dumps({"ipv4Unicast": {"as": 65001}})
        if "show running-config" in command:
            return running_config
        if "show ip ospf json" in command:
            return json.dumps({"routerId": "10.255.0.1"})
        if "show ip ospf neighbor json" in command:
            return json.dumps(
                {
                    "neighbors": {
                        "10.255.0.2": [
                            {
                                "ifaceName": "eth0:10.0.0.1",
                                "ifaceAddress": "10.0.0.2",
                                "nbrState": "Full/DR",
                            }
                        ]
                    }
                }
            )
        if "show bgp ipv4 unicast neighbors 10.0.0.2 routes json" in command:
            return json.dumps({"routes": {"192.0.2.0/24": []}})
        return ""

    ops = FrrFaultOps(SimpleNamespace(exec=execute), "r1")
    assert ops.bgp_asn() == 65001
    assert ops.bgp_established_peers() == {"10.0.0.2"}
    assert ops.bgp_ttl_security_enabled() is True
    assert ops.bgp_received_prefixes("10.0.0.2") == {"192.0.2.0/24"}
    assert ops.ospf_router_id() == "10.255.0.1"
    assert ops.ospf_interface_neighbor_full("eth0") is True
    assert ops.isis_metric_style() == "wide"
    assert ops.isis_level() == "level-2-only"
    assert ops.isis_hello_authentication() == {"eth0": "none"}

    ops.set_bgp_password("10.0.0.2", "secret123")
    assert any("neighbor 10.0.0.2 password secret123" in cmd for cmd in recorded)


def test_srlinux_fault_ops_bgp_ospf_and_isis() -> None:
    api = Mock()
    api.srl_get_bgp_as.return_value = 65100
    api.srl_bgp_neighbors.return_value = {
        "10.0.0.2": {"state": "established", "notification": None},
        "10.0.0.3": {"state": "active", "notification": None},
    }
    api.srl_exec_cli.return_value = (
        "set / network-instance default protocols bgp neighbor 10.0.0.2 "
        "authentication password secret"
    )
    api.srl_protocol_instance.side_effect = [
        {"name": "default", "router-id": "10.255.0.10"},
        {"name": "default", "level-capability": "L2"},
        {
            "name": "default",
            "interface": [
                {"interface-name": "ethernet-1/1.0", "passive": False},
                {"interface-name": "lo0.0", "passive": True},
            ],
        },
        {
            "name": "default",
            "interface": [
                {"interface-name": "ethernet-1/1.0", "passive": False},
            ],
        },
    ]

    ops = SrLinuxFaultOps(SimpleNamespace(lab_api=api), "leaf1")
    assert ops.bgp_asn() == 65100
    assert ops.bgp_established_peers() == {"10.0.0.2"}
    assert ops.bgp_password_configured("10.0.0.2") is True
    assert ops.ospf_router_id() == "10.255.0.10"
    assert ops.isis_level() == "level-2-only"
    assert ops.isis_hello_authentication() == {"e1-1": "none"}

    ops.set_bgp_password("10.0.0.2", "pw123")
    api.srl_configure.assert_called_with(
        "leaf1",
        "/network-instance default protocols bgp neighbor 10.0.0.2 authentication password pw123",
    )
    ops.set_isis_hello_password("K7m4P9r2")
    api.srl_configure.assert_called_with(
        "leaf1",
        "/network-instance default protocols isis instance default interface ethernet-1/1.0 authentication key crypto-algorithm hmac-md5",
        "/network-instance default protocols isis instance default interface ethernet-1/1.0 authentication key auth-password K7m4P9r2",
        "/network-instance default protocols isis instance default interface ethernet-1/1.0 authentication hello-authentication generate true",
        "/network-instance default protocols isis instance default interface ethernet-1/1.0 authentication hello-authentication check-received strict",
    )
