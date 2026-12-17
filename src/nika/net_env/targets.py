"""Scenario-side benchmark target context and pure target-selection helpers."""

from __future__ import annotations

import random
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nika.topology.inventory import (
    first_data_interface,
    parse_endpoint,
    topology_for_targets,
)
from nika.utils.errors import NikaScenarioError

if TYPE_CHECKING:
    from nika.net_env.base import NetworkEnvBase


class NoValidTargetError(NikaScenarioError, ValueError):
    """The declared topology has no eligible target for a failure."""


@dataclass(frozen=True)
class InjectTargetContext:
    """Inputs for resolving one benchmark row's inject params.

    ``rng`` is already advanced by the shared pre-draws (``host0`` .. ``lb0``);
    hooks must draw only from it and in a fixed order.
    """

    failure: str
    scenario: str
    topo_size: str
    seed: int
    deploy_options: Mapping[str, Any] | None
    net_env: NetworkEnvBase
    rng: random.Random
    backend: str
    roles: dict[str, list[str]]
    hosts: list[str]
    routers: list[str]
    switches: list[str]
    servers: dict[str, list[str]]
    bmv2: list[str]
    controllers: list[str]
    host_pool: list[str]
    router_pool: list[str]
    host0: str
    router0: str
    dns0: str
    dhcp0: str
    web0: str
    lb0: str


# A Containerlab flap takes the port's carrier down, so the routers reroute at
# once and move traffic back only after the IGP adjacency returns (about 7 s on
# SR Linux IS-IS). An up period longer than that makes every down period an
# outage on the probed path.
CARRIER_FLAP_UP_SEC = "12"


def choice(rng: random.Random, pool: list[str] | None, fallback: str) -> str:
    items = pool or []
    if not items:
        return fallback
    return rng.choice(items)


def first(items: list[str] | None) -> str | None:
    return items[0] if items else None


def prefer_named(items: list[str], preferred: str, fallback: str) -> str:
    if preferred in items:
        return preferred
    return first(items) or fallback


def role_subset(
    candidates: list[str], roles: dict[str, list[str]], role: str
) -> list[str]:
    """Candidates holding ``role``; every candidate when none does."""
    members = set(roles.get(role) or ())
    return [node for node in candidates if node in members] or list(candidates)


def loaded_inventory(net_env: Any) -> dict[str, Any]:
    """The net_env's loaded scenario inventory (``{}`` when absent)."""
    inventory = getattr(net_env, "inventory", None)
    return inventory if isinstance(inventory, dict) else {}


def device_interfaces(net_env: Any) -> dict[str, list[str]]:
    mapping: dict[str, set[str]] = defaultdict(set)

    topo = topology_for_targets(net_env)
    if topo:
        for link in topo:
            for endpoint in link:
                device, intf = parse_endpoint(endpoint)
                if device and intf:
                    mapping[device].add(intf)
    else:
        spec = net_env.get_lab_spec()
        if spec is not None:
            for link in spec.links:
                for endpoint in link.endpoints:
                    device, intf = parse_endpoint(endpoint)
                    if device and intf:
                        mapping[device].add(intf)

    return {device: sorted(intfs) for device, intfs in mapping.items()}


def choice_interface(
    rng: random.Random,
    net_env: Any,
    device: str,
    backend: str,
) -> str:
    ifaces = device_interfaces(net_env).get(device) or []
    if ifaces:
        return rng.choice(ifaces)
    if backend != "containerlab":
        return "eth0"
    return first_data_interface(net_env, device)


def first_iface(ifaces: list[str], fallback: str = "eth0") -> str:
    if not ifaces:
        return fallback
    return sorted(ifaces, key=lambda name: (len(name), name))[0]
