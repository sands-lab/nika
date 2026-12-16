"""Shared helpers for deterministic failure injection parameter resolution."""

from __future__ import annotations

import ipaddress
import re

from nika.runtime.base import LabRuntime


def derive_incorrect_ip(runtime: LabRuntime, host: str, intf: str = "eth0") -> str:
    """Return a wrong CIDR by incrementing the host part of the current address.

    Addresses that answer ARP on the segment or are configured on any lab node
    are skipped: reusing another host's address would turn the fault into an
    IP conflict. Hosts on /32 links reach other hosts through a router, so
    ARP alone misses them.
    """
    current = runtime.get_host_ip(host, intf, with_prefix=True)
    if not current:
        raise ValueError(f"Cannot derive incorrect IP: no address on {host}:{intf}")
    network = ipaddress.ip_interface(current)
    prefix = network.network.prefixlen
    host_int = int(network.ip)
    edges = {network.network.network_address, network.network.broadcast_address}
    in_use = lab_ipv4_addresses(runtime)
    for offset in (1, 2, 3, -1, -2, *range(4, 21)):
        candidate = ipaddress.ip_address(host_int + offset)
        if candidate.is_multicast or candidate.is_reserved or candidate.is_loopback:
            continue
        if (prefix < 31 and candidate in edges) or str(candidate) in in_use:
            continue
        neighbor = runtime.exec(
            host,
            f"ping -c 1 -W 1 {candidate} >/dev/null 2>&1; "
            f"ip neigh show {candidate} dev {intf}",
            timeout=10,
        )
        if "lladdr" in (neighbor or ""):
            continue
        return f"{candidate}/{prefix}"
    raise ValueError(f"Cannot derive incorrect IP for {host}:{intf}")


def lab_ipv4_addresses(runtime: LabRuntime) -> set[str]:
    """IPv4 addresses configured on any lab node."""
    in_use: set[str] = set()
    for node in runtime.list_nodes() or []:
        try:
            output = runtime.exec(node, "ip -4 -o addr show 2>/dev/null", timeout=10)
        except RuntimeError:
            continue
        in_use |= set(re.findall(r"inet (\d+\.\d+\.\d+\.\d+)/", output or ""))
    return in_use


def unused_address_near(runtime: LabRuntime, address: str, prefix: int = 24) -> str:
    """Return an address next to ``address`` that no lab node holds.

    Used for a resolver or server address that is wrong the way an operator
    gets it wrong (a stale or mistyped neighbor of the real one), instead of a
    documentation range such as TEST-NET that reads as injected.
    """
    base = ipaddress.ip_address(address)
    network = ipaddress.ip_network(f"{base}/{prefix}", strict=False)
    edges = {network.network_address, network.broadcast_address}
    in_use = lab_ipv4_addresses(runtime)
    for offset in (1, 2, 3, 4, -1, -2, -3, 10, 20):
        candidate = base + offset
        if candidate in network and candidate not in edges:
            if str(candidate) not in in_use:
                return str(candidate)
    raise ValueError(f"No unused address near {address}")


def derive_wrong_gateway(runtime: LabRuntime, host: str) -> str:
    """Return a wrong gateway by changing the last octet to 254."""
    gateway = runtime.get_default_gateway(host)
    if not gateway:
        raise ValueError(f"Cannot derive wrong gateway: no default route on {host}")
    parts = gateway.split(".")
    parts[-1] = "254"
    return ".".join(parts)


def resolve_victim_host(runtime: LabRuntime, router: str) -> str:
    """Pick a victim device connected to ``router``.

    Prefer client/pc/host names; otherwise any connected peer that is not an
    obvious fabric switch role. On router-only labs (e.g. ISP city
    slugs), fall back to the lexicographically first connected peer.
    """
    connected = list(runtime.get_connected_devices(router))
    client_hosts = sorted(
        dev for dev in connected if any(key in dev for key in ("client", "pc", "host"))
    )
    if client_hosts:
        return client_hosts[0]
    hosts = sorted(
        dev
        for dev in connected
        if not any(key in dev for key in ("switch", "router", "leaf", "spine"))
    )
    if hosts:
        return hosts[0]
    peers = sorted(dev for dev in connected if dev and dev != router)
    if peers:
        return peers[0]
    raise ValueError(f"No victim host found for router {router}")


def resolve_victim_host_ip(
    runtime: LabRuntime, router: str, *, with_prefix: bool = True
) -> str:
    """Return the data-plane IP (with prefix) for the victim host of ``router``."""
    victim = resolve_victim_host(runtime, router)
    iface = "eth1" if any(key in victim for key in ("client", "pc")) else "eth0"
    ip = runtime.get_host_ip(victim, iface, with_prefix=with_prefix)
    if ip is None:
        # Prefer the iface facing ``router`` when eth0 is not the peering link.
        for candidate in runtime.get_host_interfaces(victim):
            if candidate == "lo":
                continue
            ip = runtime.get_host_ip(victim, candidate, with_prefix=with_prefix)
            if ip is not None:
                break
    if ip is None:
        ip = runtime.get_host_ip(victim, with_prefix=with_prefix)
    if ip is None:
        raise ValueError(f"Cannot resolve IP for victim host {victim!r}")
    return ip
