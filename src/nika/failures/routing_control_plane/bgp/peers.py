"""Symmetric BGP peer resolution helpers for session-mismatch failures."""

from __future__ import annotations

import ipaddress

from nika.failures.routing_control_plane.bgp_oracle import oracle_bgp_peers
from nika.failures.support.benchmark_targets import loaded_inventory
from nika.platforms.fault_ops import native_router_profile


def symmetric_bgp_peer(net_env, host: str) -> str | None:
    """Return the sole BGP peer of ``host`` when it peers with exactly one router."""
    peers = [peer for peer in oracle_bgp_peers(net_env, host) if peer != host]
    return peers[0] if len(peers) == 1 else None


def design_bgp_neighbor_peers(
    net_env, host: str, *, ebgp_only: bool = False
) -> list[tuple[ipaddress.IPv4Address, str]]:
    """Resolve ``(neighbor_ip, remote_router)`` pairs from ``routing_design``."""
    design = getattr(net_env, "routing_design", None)
    routers = getattr(design, "routers", None)
    if not isinstance(routers, dict):
        return []
    router = routers.get(host)
    if router is None:
        return []
    ip_to_router: dict[ipaddress.IPv4Address, str] = {}
    for name, item in routers.items():
        for iface in getattr(item, "interfaces", ()):
            addr = getattr(iface, "address", None)
            if not addr:
                continue
            try:
                ip = ipaddress.ip_interface(str(addr)).ip
            except ValueError:
                continue
            if isinstance(ip, ipaddress.IPv4Address):
                ip_to_router[ip] = name
    local_asn = getattr(router, "asn", None)
    pairs: list[tuple[ipaddress.IPv4Address, str]] = []
    for nbr in getattr(router, "neighbors", ()):
        if (
            ebgp_only
            and local_asn is not None
            and getattr(nbr, "remote_as", None) == local_asn
        ):
            continue
        addr = getattr(nbr, "address", None)
        if not addr:
            continue
        try:
            ip = ipaddress.IPv4Address(str(addr))
        except ValueError:
            continue
        peer = ip_to_router.get(ip)
        if peer and peer != host:
            pairs.append((ip, peer))
    return pairs


def ttl_security_symmetric_peer(net_env, host: str) -> str | None:
    """Return the sole affected peer for a one-sided BGP TTL security fault.

    FRR and SONiC enable ``ttl-security hops 1`` on every BGP neighbor of
    ``host``; IOS XR enables ``ttl-security`` only on external (eBGP) neighbors.
    Attribution is symmetric only when that mutation touches one peer router.
    """
    if native_router_profile(net_env, host) == "iosxr":
        bgp = loaded_inventory(net_env).get("bgp")
        sessions = bgp.get("sessions") if isinstance(bgp, dict) else None
        if sessions:
            ebgp_peers = sorted(
                {
                    str(s["remote_device"])
                    for s in sessions
                    if s.get("local_device") == host
                    and s.get("session_type") == "ebgp"
                    and s.get("remote_device")
                    and s["remote_device"] != host
                }
            )
            return ebgp_peers[0] if len(ebgp_peers) == 1 else None
        design_peers = sorted(
            {
                peer
                for _ip, peer in design_bgp_neighbor_peers(
                    net_env, host, ebgp_only=True
                )
            }
        )
        if design_peers:
            return design_peers[0] if len(design_peers) == 1 else None
    return symmetric_bgp_peer(net_env, host)


def md5_neighbor_pairs(net_env, host: str) -> list[tuple[ipaddress.IPv4Address, str]]:
    """Return inventory or design ``(remote_ip, remote_device)`` BGP peers for *host*."""
    bgp = loaded_inventory(net_env).get("bgp")
    sessions = bgp.get("sessions") if isinstance(bgp, dict) else None
    pairs: list[tuple[ipaddress.IPv4Address, str]] = []
    if sessions:
        for s in sessions:
            if (
                s.get("local_device") == host
                and s.get("remote_device")
                and s["remote_device"] != host
                and s.get("remote_ip")
            ):
                try:
                    ip = ipaddress.IPv4Address(str(s["remote_ip"]))
                except ValueError:
                    continue
                pairs.append((ip, str(s["remote_device"])))
    if not pairs:
        pairs = design_bgp_neighbor_peers(net_env, host)
    return pairs


def md5_expected_neighbor_ip(net_env, host: str) -> str | None:
    """Return the lowest inventory/design neighbor IP targeted by MD5 injection."""
    pairs = md5_neighbor_pairs(net_env, host)
    if not pairs:
        return None
    return str(min(pairs, key=lambda item: item[0])[0])


def md5_target_peer(net_env, host: str, neighbor_ip: str | None = None) -> str | None:
    """Return the peer router of the single BGP session modified by MD5 injection.

    ``BGPMd5PasswordMismatch.inject_fault`` sets TCP MD5 on one neighbor:
    ``neighbor_ip`` when provided, else the lowest IPv4 BGP neighbor.
    """
    target_ip: ipaddress.IPv4Address | None = None
    if neighbor_ip:
        try:
            target_ip = ipaddress.IPv4Address(str(neighbor_ip))
        except ValueError:
            return None

    pairs = md5_neighbor_pairs(net_env, host)
    if pairs:
        if target_ip is not None:
            for ip, peer in pairs:
                if ip == target_ip:
                    return peer
            return None
        return min(pairs, key=lambda item: item[0])[1]

    if target_ip is not None:
        return None
    return symmetric_bgp_peer(net_env, host)
