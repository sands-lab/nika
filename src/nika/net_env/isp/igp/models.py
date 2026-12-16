"""IGP topology records shared by the compiler and router renderers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PlannedInterface:
    name: str
    link_id: str
    collision_domain: str
    peer_device: str
    peer_address: str
    address: str
    prefixlen: int
    subnet: str
    metric: int
    passive: bool = False
    # IP MTU when the link runs below Ethernet's 1500 (tunnelled backhaul).
    mtu: int | None = None


@dataclass(frozen=True)
class PlannedNode:
    node_id: str
    device_name: str
    loopback: str
    router_id: str
    interfaces: tuple[PlannedInterface, ...]
    startup_commands: tuple[str, ...]
    frr_conf: str


@dataclass(frozen=True)
class PlannedLink:
    link_id: str
    collision_domain: str
    source_node_id: str
    target_node_id: str
    endpoint_a: str
    endpoint_b: str
    iface_a: str
    iface_b: str
    address_a: str
    address_b: str
    subnet: str
    metric: int


@dataclass(frozen=True)
class IspPlan:
    topology_name: str
    igp: str
    metric_strategy: str
    constant_metric: int
    nodes: tuple[PlannedNode, ...]
    links: tuple[PlannedLink, ...]
    inventory: dict[str, Any]
