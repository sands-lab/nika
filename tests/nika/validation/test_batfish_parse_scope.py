"""Batfish analysis rejects ignored routing statements and normalizes syntax."""

import pytest

from nika.validation.batfish.client import unaccepted_parse_warnings
from nika.validation.batfish.snapshot import normalize_frr_for_batfish
from nika.validation.batfish.vendor_bgp import iosxr_batfish_config

pytestmark = pytest.mark.unit


def test_only_routing_neutral_parse_warnings_are_accepted():
    warnings = [
        {"Text": "no shutdown", "Comment": "This syntax is unrecognized"},
        {"Text": "domain ipv4 host r2 10.0.0.1", "Comment": "x"},
        {
            "Text": " neighbor 10.0.0.1\n",
            "Comment": "Duplicate IP peer group in neighbor config.",
        },
        {
            "Text": "neighbor 10.0.0.1 maximum-prefix 10",
            "Comment": "This syntax is unrecognized",
        },
    ]
    assert unaccepted_parse_warnings(warnings) == [warnings[-1]]


def test_iosxr_one_line_static_routes_and_circuit_type_are_normalized():
    config = (
        "router static\n"
        "  address-family ipv4 unicast 198.18.1.10/32 GigabitEthernet0/0/0/2 100.64.0.17\n"
        "!\nrouter isis CORE\n interface GigabitEthernet0/0/0/0\n  circuit-type level-2\n"
    )
    normalized = iosxr_batfish_config(config)
    assert (
        "  address-family ipv4 unicast\n"
        "   198.18.1.10/32 GigabitEthernet0/0/0/2 100.64.0.17\n"
    ) in normalized
    assert "  circuit-type level-2-only\n" in normalized


def test_frr_bare_ipv4_address_family_is_normalized():
    config = (
        "router bgp 65001\n address-family ipv4\n  neighbor 10.0.0.2 route-map IN in\n"
    )
    assert " address-family ipv4 unicast\n" in normalize_frr_for_batfish(config)


def test_iosxr_projection_requires_both_external_policy_bindings():
    config = (
        "router bgp 65001\n neighbor 10.0.0.2\n  remote-as 65002\n"
        "  address-family ipv4 unicast\n   route-policy IMPORT in\n"
        "   route-policy EXPORT out\n  !\n !\n!\n"
        "router bgp 65001\n no bgp unsafe-ebgp-policy\n!\n"
    )
    projected = iosxr_batfish_config(config)
    assert "route-policy EXPORT out" in projected
    assert "no bgp unsafe-ebgp-policy" not in projected
    with pytest.raises(
        ValueError, match="explicit external import and export policies"
    ):
        iosxr_batfish_config(config.replace("   route-policy IMPORT in\n", ""))


def test_xr_missing_policy_switch_in_reopened_bgp_keeps_peer_policies():
    config = (
        "router bgp 65001\n neighbor 10.0.0.2\n  remote-as 65002\n!\n"
        "router bgp 65001\n no bgp unsafe-ebgp-policy\n"
        " neighbor 10.0.0.2\n  address-family ipv4 unicast\n"
        "   route-policy PASS in\n   route-policy PASS out\n!\n"
    )
    projected = iosxr_batfish_config(config)
    assert "unsafe-ebgp-policy" not in projected
    assert "router bgp 65001\n neighbor 10.0.0.2\n  address-family" in projected
    with pytest.raises(ValueError, match="explicit external"):
        iosxr_batfish_config(config.replace("   route-policy PASS out\n", ""))


def test_recursive_ebgp_discard_requires_a_resolvable_next_hop():
    policy = (
        "router bgp 65001\n bgp disable-ebgp-connected-route-check\n!\n"
        "route-map IN permit 5\n match community BH-SIGNAL\n set ip next-hop 192.0.2.1\n!\n"
    )
    route = "ip route 192.0.2.1/32 Null0\n"
    projected = normalize_frr_for_batfish(route + policy)
    assert "disable-ebgp-connected-route-check" not in projected
    assert route in projected and "set ip next-hop 192.0.2.1" in projected
    with pytest.raises(ValueError, match="discard"):
        normalize_frr_for_batfish(policy)
    with pytest.raises(ValueError, match="recursive"):
        normalize_frr_for_batfish(
            route + policy.replace(" bgp disable-ebgp-connected-route-check\n", "")
        )


def test_isis_scope_does_not_hide_other_sonic_routing_warnings():
    warnings = [
        {"Filename": "sonic_configs/r/frr.conf", "Text": text}
        for text in ("ip router isis default", "redistribute isis", "ip ospf cost bad")
    ]
    assert unaccepted_parse_warnings(warnings) == warnings
    assert (
        unaccepted_parse_warnings(warnings, unmodeled_protocols=["isis"])
        == warnings[1:]
    )
