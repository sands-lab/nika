from ipaddress import IPv4Address
from types import SimpleNamespace

import pytest

from nika.net_env.utils.containerlab import mgmt_subnet as mgmt

pytestmark = pytest.mark.unit


def test_management_address_pools(monkeypatch):
    monkeypatch.setattr(mgmt, "_docker_subnets", lambda: {})
    lab = "isp_abilene__subnet_test_a"
    subnet = mgmt.mgmt_ipv4_subnet(lab)
    assert subnet != mgmt.mgmt_ipv4_subnet("isp_abilene__subnet_test_b")
    assert subnet.endswith(".0/24")
    assert mgmt.mgmt_ipv4_address("min3clos__subnet_test", 2).startswith("172.100.")
    small = mgmt.mgmt_ipv4_addresses(lab, 253)
    assert small[0] == mgmt.mgmt_ipv4_address(lab, 2)
    assert small[-1] == mgmt.mgmt_ipv4_address(lab, 254)

    network = mgmt.mgmt_ipv4_network("isp_cogentco__lab1", 394)
    addresses = mgmt.mgmt_ipv4_addresses("isp_cogentco__lab1", 394)
    assert network.prefixlen == 22 and str(network).startswith("172.101.")
    assert len(set(addresses)) == 394
    assert all(IPv4Address(a) in network for a in addresses)
    assert str(network[1]) not in addresses
    with pytest.raises(ValueError):
        mgmt.mgmt_ipv4_network("isp_huge", 1022)


def test_similar_lab_names_cannot_claim_another_bridge(monkeypatch):
    # Exercise Docker network discovery with a fixed inventory, including IPv6.
    inventory = ""

    def run(command, **kwargs):
        assert command[:2] == ["docker", "network"]
        if command[2] == "ls":
            return SimpleNamespace(stdout="net1" if inventory else "")
        assert command[2] == "inspect" and command[-1] == "net1"
        return SimpleNamespace(stdout=inventory)

    monkeypatch.setattr(mgmt, "subprocess", SimpleNamespace(run=run))
    original = mgmt.mgmt_ipv4_network("x1", 300)
    inventory = f"br-x10 {original} fd00::/64"
    assert mgmt.mgmt_ipv4_network("x1", 300) != original
    inventory = f"br-x1 {original} fd00::/64"
    assert mgmt.mgmt_ipv4_network("x1", 300) == original
