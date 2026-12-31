"""Protocol-focused facet base classes composed into :class:`RouterFaultOps`."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import NoReturn

from nika.utils.errors import RuntimeCapabilityError


@dataclass(frozen=True)
class TunnelPeer:
    """The single peer of a point-to-point tunnel interface."""

    public_key: str
    allowed_addresses: tuple[str, ...]
    # Seconds since the last successful handshake; None if there was none.
    handshake_age_sec: float | None


@dataclass(frozen=True)
class SourceNat:
    """A source NAT rule as the router reports it."""

    source_prefix: str
    to_address: str
    to_ports: str | None = None
    protocol: str | None = None


@dataclass(frozen=True)
class OspfNeighbor:
    """An OSPFv2 neighbor on a native interface."""

    router_id: str
    address: str
    interface: str
    state: str


class RouterFaultOpsBase:
    """Shared lifecycle, config snapshot, and process operations on one router."""

    profile = "native"
    # Whether the router's port state follows the link of its container
    # interface. XRd ignores Linux link state: its ports stay up and drop.
    port_follows_link = True

    def __init__(self, runtime, node: str):
        self.runtime = runtime
        self.node = node

    def _unsupported(self, operation: str) -> NoReturn:
        raise RuntimeCapabilityError(
            f"{operation} is not supported on {self.profile} router {self.node!r}."
        )

    def save_config(self) -> str:
        """Return the running configuration, to restore it after a failure."""
        self._unsupported("Saving the running configuration")

    def restore_config(self, saved: str) -> None:
        """Replace the running configuration with one returned by ``save_config``."""
        self._unsupported("Restoring the running configuration")

    def frr_shell(self, command: str) -> str:
        """Run a shell command beside the router's FRR (``vtysh``, ``/etc/frr``).

        Only platforms that route with FRR implement it. A failure whose FRR
        implementation needs nothing else from the node runs unchanged there.
        """
        self._unsupported("Running FRR commands")

    def stop_routing_process(self) -> None:
        """Stop the routing process the way a crash would."""
        self._unsupported("Stopping the routing process")

    def routing_process_status(self) -> dict[str, bool]:
        """Map platform process identifiers to whether they are active."""
        self._unsupported("Reading routing processes")

    def start_routing_process(self, saved: dict[str, bool]) -> None:
        """Restore the processes running in a pre-injection status snapshot."""
        self._unsupported("Starting routing processes")


class BgpFaultOps(RouterFaultOpsBase):
    """BGP session, policy, origination, and transport filter operations."""

    def bgp_asn(self) -> int:
        """Return the running local BGP ASN."""
        self._unsupported("Reading the BGP ASN")

    def bgp_prefix_paths(self, prefix: str) -> list[dict]:
        """Return every IPv4 BGP path for exactly ``prefix``; raise on unreadable output."""
        self._unsupported("Reading BGP paths")

    def bgp_table(self) -> dict[str, list[dict]]:
        """Return all IPv4 unicast BGP paths by prefix; raise on unreadable output."""
        self._unsupported("Reading the BGP table")

    def set_bgp_asn(self, asn: int) -> None:
        """Replace the local BGP ASN, keeping the rest of the BGP configuration."""
        self._unsupported("Changing the BGP ASN")

    def bgp_networks(self) -> list[str]:
        """Return the prefixes the router originates with BGP ``network`` statements."""
        self._unsupported("Listing BGP networks")

    def withdraw_bgp_network(self, prefix: str) -> None:
        """Remove the BGP ``network`` statement for ``prefix``."""
        self._unsupported("Withdrawing a BGP network")

    def bgp_established_peers(self) -> set[str]:
        """Return the addresses of Established BGP peers."""
        self._unsupported("Reading BGP sessions")

    def reset_bgp_session(self, peer: str) -> None:
        """Hard-reset the BGP session to ``peer``, like ``clear ip bgp``."""
        self._unsupported("Resetting a BGP session")

    def bgp_received_prefix_count(self, peer: str) -> int:
        """Return the current IPv4 prefix count received from ``peer``."""
        self._unsupported("Reading received BGP prefixes")

    def bgp_accepted_prefix_count(self, peer: str) -> int:
        """Return IPv4 prefixes from ``peer`` that pass the input route policy."""
        self._unsupported("Reading accepted BGP prefixes")

    def set_bgp_ipv4_unicast(self, peer: str, enabled: bool) -> None:
        """Activate or deactivate IPv4 unicast for one BGP neighbor."""
        self._unsupported("Changing BGP IPv4 unicast activation")

    def bgp_ipv4_unicast_status(self, peer: str) -> dict:
        """Read family configuration, IPv4 activation, negotiation, state, and prefix count."""
        self._unsupported("Reading BGP IPv4 unicast activation")

    def restore_bgp_ipv4_unicast(self, peer: str, configuration: str) -> None:
        """Restore the opaque family configuration returned by the status reader."""
        self._unsupported("Restoring BGP IPv4 unicast activation")

    def bgp_prefix_limit(self, peer: str) -> int | None:
        """Return the configured IPv4 prefix limit for ``peer``, if present."""
        self._unsupported("Reading a BGP prefix limit")

    def set_bgp_prefix_limit(self, peer: str, limit: int) -> None:
        """Set a terminating IPv4 prefix limit without an automatic restart."""
        self._unsupported("Setting a BGP prefix limit")

    def bgp_prefix_limit_exceeded(self, peer: str) -> bool:
        """Whether the session is held down because it exceeded its prefix limit."""
        self._unsupported("Reading BGP prefix-limit state")

    def bgp_last_notification(self, peer: str) -> str | None:
        """Return the last received BGP NOTIFICATION reason from ``peer``."""
        self._unsupported("Reading a BGP notification")

    def bgp_open_rejections(self, peer: str) -> list[str]:
        """Return timestamped records of OPENs refused for a wrong AS from ``peer``."""
        self._unsupported("Reading BGP OPEN rejections")

    def permit_bgp_prefixes(self, prefix: str, length: int) -> None:
        """Permit more-specifics of ``prefix`` with ``length`` in bound BGP policies."""
        self._unsupported("Permitting BGP prefixes")

    def advertise_bgp_prefixes(self, prefixes: list[str]) -> None:
        """Back the prefixes with discard routes and originate them in BGP."""
        self._unsupported("Advertising BGP prefixes")

    def has_bgp_route(self, prefix: str) -> bool:
        """Whether the IPv4 BGP table has an available path to ``prefix``."""
        self._unsupported("Reading a BGP route")

    def check_tcp_md5_support(self) -> None:
        """Verify the router kernel/platform supports TCP MD5 before mutating."""
        return

    def set_bgp_password(self, peer: str, password: str | None) -> None:
        """Set TCP MD5 authentication for one peer, or remove it with ``None``."""
        self._unsupported("Changing a BGP neighbor password")

    def bgp_password_configured(self, peer: str) -> bool:
        """Whether the neighbor has a TCP MD5 password."""
        self._unsupported("Reading a BGP neighbor password")

    def bgp_received_prefixes(self, peer: str) -> set[str]:
        """Return IPv4 prefixes currently learned through the selected BGP peer."""
        self._unsupported("Reading routes from a BGP peer")

    def remote_bgp_prefixes(self) -> list[str]:
        """Return the active BGP-learned prefixes the router does not serve itself."""
        self._unsupported("Listing BGP-learned prefixes")

    def originate_bgp_prefix(self, prefix: str) -> None:
        """Answer for ``prefix`` locally and advertise it to every BGP peer."""
        self._unsupported("Originating a BGP prefix")

    def bgp_advertised_to(self, prefix: str) -> list[str]:
        """Return the peers ``prefix`` is advertised to."""
        self._unsupported("Reading BGP advertisements")

    def drop_bgp_session_policy(self, peer: str | None = None) -> None:
        """Remove usable policies from one eBGP peer, or all peers by default.

        The platform default then rejects every route on those sessions.
        """
        self._unsupported("Removing BGP session policies")

    def bgp_import_prefix_ranges(self) -> dict[str, tuple[str, int]]:
        """Single-entry aggregate filters bound to BGP import policies.

        Map the native filter identifier to (aggregate, maximum length).
        Exact matches report the aggregate's own length.
        """
        self._unsupported("Reading BGP import prefix ranges")

    def set_bgp_import_prefix_range(
        self, name: str, prefix: str, maximum_length: int
    ) -> None:
        """Change an existing import filter's length match and refresh imports."""
        self._unsupported("Changing BGP import prefix ranges")

    def bgp_session_policy_dropped(self, peer: str | None = None) -> bool:
        """Whether the selected eBGP sessions lack usable import and export policies."""
        self._unsupported("Reading BGP session policies")

    def restore_bgp_session_policy(self, saved: str, peer: str) -> bool:
        """Restore only this peer's policy bindings from a saved config and check them."""
        self._unsupported("Restoring BGP session policies")

    def enable_bgp_ttl_security(self) -> None:
        """Enable one-hop receive TTL security and reset BGP sessions."""
        self._unsupported("Enabling BGP TTL security")

    def disable_bgp_ttl_security(self) -> None:
        """Remove one-hop receive TTL security and reset BGP sessions."""
        self._unsupported("Disabling BGP TTL security")

    def bgp_ttl_security_enabled(self) -> bool:
        """Whether every BGP neighbor has one-hop receive TTL security."""
        self._unsupported("Reading BGP TTL security")

    def bgp_ttl_secured_neighbors(self) -> set[str]:
        """Return the BGP neighbors that currently have one-hop receive TTL security."""
        self._unsupported("Reading BGP TTL security")

    def reset_bgp(self) -> None:
        """Reset every BGP session so a recovered TTL-security config takes effect."""
        self._unsupported("Resetting BGP sessions")

    def block_bgp_transport(self) -> None:
        """Drop BGP (TCP 179) in every direction and reset the sessions."""
        self._unsupported("Blocking BGP transport")

    def bgp_transport_blocked(self) -> bool:
        """Whether BGP transport traffic is blocked."""
        self._unsupported("Reading BGP transport filters")


class OspfFaultOps(RouterFaultOpsBase):
    """OSPFv2 area, neighbor, timer, LSA, and transport filter operations."""

    def ospf_area_ranges(self, area: str) -> dict[str, bool]:
        """Return area ranges mapped to whether they suppress advertisements."""
        self._unsupported("Reading OSPF area ranges")

    def set_ospf_area_ranges(
        self, area: str, prefixes: list[str], suppress: bool
    ) -> None:
        """Add suppressing ranges, or remove those exact ranges."""
        self._unsupported("Changing OSPF area ranges")

    def ospf_summary_lsa_ids(self, area: str) -> set[str]:
        """Return live Type-3 LSA link-state IDs in the specified area."""
        self._unsupported("Reading OSPF summary LSAs")

    def ospf_neighbors(self) -> list[OspfNeighbor]:
        """Return OSPFv2 neighbors, including their adjacency states."""
        self._unsupported("Reading OSPF neighbors")

    def ospf_bindings(self) -> dict[str, tuple[str, ...]]:
        """Map active OSPF binding IDs to the native interfaces they cover."""
        self._unsupported("Reading OSPF bindings")

    def remove_ospf_binding(self, binding: str) -> None:
        """Remove one binding returned by ``ospf_bindings``."""
        self._unsupported("Removing an OSPF binding")

    def ospf_router_id(self) -> str | None:
        """Return the running OSPFv2 router ID."""
        self._unsupported("Reading the OSPF router ID")

    def ospf_router_lsa_ids(self) -> set[str]:
        """Return router-LSA originators in the router's OSPFv2 areas."""
        self._unsupported("Reading OSPF router LSAs")

    def ospf_neighbor_ids(self) -> set[str]:
        """Return the router IDs of OSPFv2 neighbors."""
        self._unsupported("Reading OSPF neighbor IDs")

    def set_ospf_router_id(self, router_id: str) -> None:
        """Set the OSPFv2 router ID and restart OSPF to apply it."""
        self._unsupported("Changing the OSPF router ID")

    def ospf_routes(self) -> set[str]:
        """Return active IPv4 prefixes learned through OSPF."""
        self._unsupported("Reading OSPF routes")

    def ospf_interface_areas(self) -> list[str]:
        """Return the dotted area ID of each OSPF interface binding, in order."""
        self._unsupported("Reading OSPF areas")

    def renumber_ospf_area(self, area: str, new_area: str) -> None:
        """Run the OSPF interfaces of ``area`` in ``new_area`` instead."""
        self._unsupported("Changing an OSPF area")

    def ospf_interfaces(self) -> list[str]:
        """Return the container interfaces OSPF is configured on."""
        self._unsupported("Reading OSPF interfaces")

    def ospf_neighbor_interfaces(self) -> list[str]:
        """Return the container interface of each Full OSPF adjacency, one per neighbor."""
        self._unsupported("Reading OSPF neighbors")

    def remove_ospf_interface(self, interface: str) -> None:
        """Delete the OSPF configuration that runs OSPF on container ``interface``."""
        self._unsupported("Removing an OSPF interface")

    def ospf_interface_area_type(self, interface: str) -> tuple[str, str]:
        """Return the dotted area ID and type (normal, stub, or nssa)."""
        self._unsupported("Reading an OSPF area type")

    def set_ospf_interface_area_type(self, interface: str, area_type: str) -> None:
        """Change the type of the area containing ``interface``."""
        self._unsupported("Changing an OSPF area type")

    def ospf_network_type(self, interface: str) -> str:
        """Return the OSPF network type of ``interface``.

        One of ``broadcast``, ``point-to-point``, or ``non-broadcast``.
        """
        self._unsupported("Reading an OSPF network type")

    def set_ospf_network_type(self, interface: str, network_type: str) -> None:
        """Set the OSPF network type of ``interface``."""
        self._unsupported("Changing an OSPF network type")

    def ospf_interface_timers(self, interface: str) -> tuple[int, int]:
        """Return the OSPF hello and dead intervals in seconds on ``interface``."""
        self._unsupported("Reading OSPF interface timers")

    def set_ospf_interface_timers(self, interface: str, hello: int, dead: int) -> None:
        """Set the OSPF hello and dead intervals on one interface."""
        self._unsupported("Changing OSPF interface timers")

    def ospf_interface_neighbor_full(self, interface: str) -> bool:
        """Whether ``interface`` holds a Full OSPF neighbor."""
        self._unsupported("Reading an OSPF neighbor")

    def block_ospf(self) -> None:
        """Drop OSPF (IP protocol 89) the router receives or sends."""
        self._unsupported("Blocking OSPF")

    def ospf_blocked(self) -> bool:
        """Whether OSPF traffic is blocked."""
        self._unsupported("Reading OSPF filters")

    def block_ospf_transport(self) -> str:
        """Drop incoming OSPF (IP protocol 89) and return the filter identifier."""
        self._unsupported("Blocking OSPF transport")

    def ospf_transport_blocked(self) -> bool:
        """Whether the OSPF drop filter is active on every OSPF interface."""
        self._unsupported("Reading OSPF transport filters")

    def unblock_ospf_transport(self, filter_id: str) -> None:
        """Remove the OSPF transport drop filter."""
        self._unsupported("Removing OSPF transport filters")


class IsisFaultOps(RouterFaultOpsBase):
    """IS-IS metric style, level, and hello authentication operations."""

    def isis_metric_style(self) -> str:
        """Return the configured IS-IS metric style (``narrow`` or ``wide``)."""
        self._unsupported("Reading the IS-IS metric style")

    def set_isis_metric_style(self, style: str) -> None:
        """Set the IS-IS metric style to ``narrow`` or ``wide``."""
        self._unsupported("Changing the IS-IS metric style")

    def isis_level(self) -> str:
        """Return the configured IS-IS level.

        One of ``level-1``, ``level-1-2``, or ``level-2-only``.
        """
        self._unsupported("Reading the IS-IS level")

    def set_isis_level(
        self, level: str, *, saved_config: Sequence[str] | None = None
    ) -> tuple[str, ...]:
        """Set the IS-IS instance (and circuits) to ``level``.

        Returns any platform-specific level statements captured before lowering
        the level so callers can pass them back via ``saved_config`` on recovery.
        """
        self._unsupported("Changing the IS-IS level")

    def isis_hello_authentication(self) -> dict[str, str]:
        """Return hello authentication modes on non-passive IS-IS interfaces."""
        self._unsupported("Reading IS-IS hello authentication")

    def set_isis_hello_password(self, password: str | None) -> None:
        """Set MD5 hello authentication on active circuits, or remove it."""
        self._unsupported("Changing IS-IS hello authentication")


class InterfaceFaultOps(RouterFaultOpsBase):
    """Interface state, addressing, MTU, static/connected routes, and ICMP filters."""

    def connected_routes(self) -> set[str]:
        """Return connected IPv4 subnet prefixes, excluding local host routes."""
        self._unsupported("Reading connected routes")

    def ipv4_addresses(self) -> set[str]:
        """Return the router's configured IPv4 interface addresses."""
        self._unsupported("Reading IPv4 addresses")

    def add_blackhole_route(self, prefix: str) -> None:
        """Blackhole ``prefix`` in every routing table that carries it."""
        self._unsupported("Adding a blackhole route")

    def blackhole_routes(self) -> list[str]:
        """Return blackholed IPv4 prefixes."""
        self._unsupported("Listing blackhole routes")

    def route_interface(self, prefix: str) -> str | None:
        """Return the interface of the active route to ``prefix``."""
        self._unsupported("Reading routes")

    def interface_up(self, interface: str) -> bool:
        """Whether the router's port on container ``interface`` is operationally up."""
        self._unsupported("Reading interface state")

    def reattach_interface(self, interface: str) -> None:
        """Put the port back in service after container ``interface`` returns.

        A failure that moves the interface out of the node calls this once the
        interface is back; the router's port may need to bind to it again.
        """
        self._unsupported("Reattaching an interface")

    def set_interface_mtu(self, interface: str, mtu: int) -> None:
        """Set the router's MTU on container interface ``interface``."""
        self._unsupported("Setting an interface MTU")

    def interface_mtu(self, interface: str) -> int | None:
        """Return the router's MTU on container interface ``interface``."""
        self._unsupported("Reading an interface MTU")

    def interface_addresses(self, interface: str) -> list[str]:
        """Return the CIDR addresses on container interface ``interface``."""
        self._unsupported("Reading interface addresses")

    def remove_interface_address(self, interface: str, address: str) -> None:
        """Remove one CIDR address from container interface ``interface``."""
        self._unsupported("Removing an interface address")

    def block_icmp_frag_needed(self) -> None:
        """Drop ICMP Fragmentation Needed in every direction."""
        self._unsupported("Blocking ICMP Fragmentation Needed")

    def icmp_frag_needed_blocked(self) -> bool:
        """Whether ICMP Fragmentation Needed is blocked."""
        self._unsupported("Reading ICMP filters")


class NatTunnelVrfFaultOps(RouterFaultOpsBase):
    """WireGuard tunnels, QoS/DSCP marking, VRF/VPN route targets, and source NAT."""

    def vpn_import_targets(self, vrf: str) -> set[str]:
        """Return the route targets imported by the VRF's BGP VPN policy."""
        self._unsupported("Reading VPN import route targets")

    def set_vpn_import_targets(self, vrf: str, targets: set[str]) -> None:
        """Replace only the VRF's BGP VPN import route targets."""
        self._unsupported("Changing VPN import route targets")

    def set_queue_bandwidth(self, name: str, rate_kbps: int, ceil_kbps: int) -> None:
        """Set a named egress queue's guarantee and ceiling in kbit/s."""
        self._unsupported("Setting queue bandwidth")

    def queue_state(self, name: str) -> dict[str, int]:
        """Read a named queue's rate_kbps, ceil_kbps, bytes, packets and drops."""
        self._unsupported("Reading queue state")

    def tunnel_peer(self, interface: str) -> TunnelPeer:
        """Return the configured WireGuard peer on ``interface``."""
        self._unsupported("Reading a tunnel peer")

    def set_tunnel_peer_public_key(self, interface: str, key: str) -> None:
        """Set the WireGuard peer public key on ``interface``."""
        self._unsupported("Changing a tunnel peer key")

    def set_tunnel_peer_allowed_addresses(
        self, interface: str, prefixes: list[str]
    ) -> None:
        """Set the WireGuard peer allowed addresses on ``interface``."""
        self._unsupported("Changing tunnel peer allowed addresses")

    def add_dscp_remark(
        self, interface: str, source_prefix: str, from_dscp: int, to_dscp: int
    ) -> None:
        """Rewrite DSCP before egress classification on ``interface``."""
        self._unsupported("Adding a DSCP remark")

    def dscp_remark_present(self, interface: str, from_dscp: int, to_dscp: int) -> bool:
        """Whether the specified DSCP remark rule is present on ``interface``."""
        self._unsupported("Reading DSCP remarks")

    def remove_dscp_remark(self, interface: str, from_dscp: int, to_dscp: int) -> None:
        """Remove matching DSCP remark rules from ``interface``."""
        self._unsupported("Removing a DSCP remark")

    def vrf_routes(self, vrf: str) -> list[str]:
        """Return the prefixes in a VRF routing table."""
        self._unsupported("Reading VRF routes")

    def add_source_nat(
        self,
        source_prefix: str,
        to_address: str,
        *,
        protocol: str | None = None,
        to_ports: str | None = None,
    ) -> None:
        """Add a source NAT rule ahead of the existing ones."""
        self._unsupported("Adding source NAT")

    def source_nat_rules(self) -> list[SourceNat]:
        """Return configured source NAT rules."""
        self._unsupported("Reading source NAT rules")

    def clear_nat_mappings(self, address: str) -> None:
        """Drop the TCP connection mappings to or from ``address``."""
        self._unsupported("Clearing NAT mappings")

    def nat_mapping_count(self, address: str) -> int:
        """Return the TCP mappings whose reply goes to ``address``."""
        self._unsupported("Reading NAT mappings")


class RouterFaultOps(
    BgpFaultOps,
    OspfFaultOps,
    IsisFaultOps,
    InterfaceFaultOps,
    NatTunnelVrfFaultOps,
):
    """Failure operations on one router. Platform providers override what they support."""

    def supports(self, operation: str) -> bool:
        """Return whether this provider implements ``operation``."""
        return getattr(type(self), operation) is not getattr(RouterFaultOps, operation)
