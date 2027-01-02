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
    assert normalize_frr_for_batfish(projected) == projected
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


_RENDERED_ISIS = """\
frr version 10.5.3
frr defaults traditional
hostname r1
log file /var/log/frr/frr.log informational
!
interface lo
 ip address 10.255.0.1/32
 ip router isis CORE
 isis passive
!
interface eth0
 ip address 10.0.0.0/31
 ip router isis CORE
 isis circuit-type level-2
 isis metric 10
!
interface eth1
 ip address 10.0.0.2/31
 ip router isis CORE
 isis circuit-type level-2
 isis metric 20
!
router isis CORE
 net 49.0001.0000.0aff.0001.00
 is-type level-2
 metric-style wide
!
ip prefix-list BUSINESS seq 100 permit 198.18.0.0/24
!
route-map BGP-IN permit 10
 match ip address prefix-list BUSINESS
!
router bgp 65000
 bgp router-id 10.255.0.1
 no bgp default ipv4-unicast
 neighbor 10.255.0.2 remote-as 65000
 neighbor 10.255.0.2 update-source lo
 address-family ipv4 unicast
  neighbor 10.255.0.2 activate
  neighbor 10.255.0.2 route-map BGP-IN in
 exit-address-family
!
"""

# The same router as ``write memory`` saves it: vtysh header, explicit block
# ends, and FRR's defaults (metric 10, wide metric style) omitted.
_SAVED_ISIS = """\
frr version 10.5.3
frr defaults traditional
hostname r1
log file /var/log/frr/frr.log informational
service integrated-vtysh-config
!
interface eth0
 ip address 10.0.0.0/31
 ip router isis CORE
 isis circuit-type level-2-only
exit
!
interface eth1
 ip address 10.0.0.2/31
 ip router isis CORE
 isis circuit-type level-2-only
 isis metric 20
exit
!
interface lo
 ip address 10.255.0.1/32
 ip router isis CORE
 isis passive
exit
!
router bgp 65000
 bgp router-id 10.255.0.1
 no bgp default ipv4-unicast
 neighbor 10.255.0.2 remote-as 65000
 neighbor 10.255.0.2 update-source lo
 !
 address-family ipv4 unicast
  neighbor 10.255.0.2 activate
  neighbor 10.255.0.2 route-map BGP-IN in
 exit-address-family
exit
!
router isis CORE
 is-type level-2-only
 net 49.0001.0000.0aff.0001.00
exit
!
ip prefix-list BUSINESS seq 100 permit 198.18.0.0/24
!
route-map BGP-IN permit 10
 match ip address prefix-list BUSINESS
exit
!
end
"""


def test_saved_frr_isis_projects_like_the_rendered_configuration():
    from nika.validation.batfish.frr_ibgp import project_frr_ibgp, split_frr_ibgp
    from nika.validation.batfish.isis import parse_frr_isis, project_frr_isis

    saved, rendered = split_frr_ibgp(_SAVED_ISIS), split_frr_ibgp(_RENDERED_ISIS)
    assert parse_frr_isis("r1", saved[0]) == parse_frr_isis("r1", rendered[0])
    assert project_frr_ibgp(saved[1]) == project_frr_ibgp(rendered[1])
    # Saved framing does not admit other statements or misplaced terminators.
    for bad in (
        _SAVED_ISIS.replace("service integrated-vtysh-config", "service foo"),
        _SAVED_ISIS.replace("service integrated-vtysh-config\n", "exit\n"),
        _SAVED_ISIS.replace(" is-type level-2-only\n", " metric-style narrow\n"),
        _SAVED_ISIS + "ip forwarding\n",
    ):
        with pytest.raises(ValueError, match="Unsupported FRR|after end"):
            project_frr_isis("r1", bad)


def test_saved_frr_community_list_numbers_are_dropped_in_order():
    config = (
        "bgp community-list standard BH-SIGNAL seq 5 permit 65535:666\n"
        "bgp community-list standard BH-SIGNAL seq 10 deny 65535:667\n"
        "route-map IN permit 5\n match community BH-SIGNAL\nexit\n"
    )
    normalized = normalize_frr_for_batfish(config)
    assert normalized.startswith(
        "bgp community-list standard BH-SIGNAL permit 65535:666\n"
        "bgp community-list standard BH-SIGNAL deny 65535:667\n"
    )
    with pytest.raises(ValueError, match="sequence order"):
        normalize_frr_for_batfish(config.replace("seq 10", "seq 3"))
