"""Select service addresses independently of management and telemetry networks."""

from __future__ import annotations

import functools
import ipaddress
from contextlib import closing
from typing import Any

from nika.telemetry import (
    TELEMETRY_SUBNET as TELEMETRY_SUBNET,
)
from nika.telemetry import (
    is_service_ipv4 as is_service_ipv4,
)

# Containerlab management bridge ranges used by NIKA labs.
_CLAB_MGMT_PREFIXES = ("172.100.", "172.101.", "172.20.", "172.18.")


@functools.cache
def _docker_bridge_networks() -> tuple[ipaddress.IPv4Network, ...]:
    """Subnets of Docker's default bridge, which Kathara ``bridged`` nodes join."""
    try:
        import docker

        with closing(docker.from_env()) as client:
            ipam = client.networks.get("bridge").attrs["IPAM"]["Config"]
        return tuple(
            ipaddress.IPv4Network(entry["Subnet"])
            for entry in ipam
            if "." in entry.get("Subnet", "")
        )
    except Exception:  # noqa: BLE001 - Docker default when the daemon is unreachable
        return (ipaddress.IPv4Network("172.17.0.0/16"),)


def is_management_ip(ip: str) -> bool:
    bare = ip.split("/", 1)[0]
    if bare.startswith(_CLAB_MGMT_PREFIXES):
        return True
    address = ipaddress.IPv4Address(bare)
    return any(address in network for network in _docker_bridge_networks())


def containerlab_data_eth0(runtime: Any) -> set[str] | None:
    """Return nodes with a declared eth0 data link, or None for other backends."""
    if getattr(runtime, "backend", None) != "containerlab":
        return None
    topology = getattr(runtime, "topology_file", None)
    if not topology:
        return set()
    from nika.runtime.containerlab.parse import parse_clab_topology

    return {
        node
        for link in parse_clab_topology(topology).links
        for endpoint in link.endpoints
        for node, interface in [endpoint.split(":", 1)]
        if interface == "eth0"
    }


def management_networks(runtime: Any) -> tuple[ipaddress.IPv4Network, ...]:
    """Return Docker bridge networks used by Kathara bridged nodes."""
    return (
        _docker_bridge_networks()
        if getattr(runtime, "backend", None) == "kathara"
        else ()
    )
