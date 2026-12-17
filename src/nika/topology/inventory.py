"""RFC 8345-style termination-point inventory for network topologies.

Do not use ``NetworkEnvBase.get_topology()`` for interface inventory: Kathara's
implementation keeps only the first two members of a collision domain.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

# Prefix of the Kathara links of the out-of-band management network shared by
# every telemetry kind. Link names stay on the host; not a scenario link.
TELEMETRY_LINK_PREFIX = "nika_telemetry_"

_INTF_TAIL_RE = re.compile(r"(\d+)(?:-(\d+))?$")


def is_telemetry_link(link: str) -> bool:
    """Whether a Kathara link belongs to the management network, not the scenario."""
    return link.startswith(TELEMETRY_LINK_PREFIX)


def parse_endpoint(endpoint: str) -> tuple[str, str]:
    device, _, intf = endpoint.partition(":")
    return device, intf or ""


@dataclass(frozen=True)
class _TargetTopology:
    pairs: tuple[tuple[str, str], ...]
    links: tuple[tuple[str, tuple[str, ...]], ...]
    by_endpoint: dict[str, tuple[tuple[str, ...], ...]]


def snapshot_target_topology(net_env: Any) -> None:
    """Index every termination point once for this offline deployment."""
    pairs = tuple(net_env.get_topology())
    links = tuple(_collect_links(net_env))
    by_endpoint = defaultdict(list)
    for _, members in links:
        for endpoint in set(members):
            by_endpoint[endpoint].append(members)
    net_env._target_topology = _TargetTopology(
        pairs, links, {key: tuple(value) for key, value in by_endpoint.items()}
    )


def topology_for_targets(net_env: Any):
    if (snapshot := getattr(net_env, "_target_topology", None)) is not None:
        return snapshot.pairs
    return net_env.get_topology()


def links_at_endpoint(net_env: Any, endpoint: str) -> tuple[tuple[str, ...], ...]:
    """Keep all matches so ambiguous root causes still fail resolution."""
    if (snapshot := getattr(net_env, "_target_topology", None)) is not None:
        return snapshot.by_endpoint.get(endpoint, ())
    return tuple(
        members for _, members in _collect_links(net_env) if endpoint in members
    )


def iter_link_termination_points(net_env: Any) -> list[tuple[str, tuple[str, ...]]]:
    """Return every termination point on each link, including multi-access links."""
    if (snapshot := getattr(net_env, "_target_topology", None)) is not None:
        return list(snapshot.links)
    return _collect_links(net_env)


def link_peer(net_env: Any, node: str, intf: str) -> tuple[str, str] | None:
    """Other end of the point-to-point link at ``node:intf``."""
    needle = (node, intf)
    for _key, raw in iter_link_termination_points(net_env):
        ends = [parse_endpoint(str(item)) for item in raw]
        if len(ends) == 2 and needle in ends:
            return ends[1] if ends[0] == needle else ends[0]
    return None


def _collect_links(net_env: Any) -> list[tuple[str, tuple[str, ...]]]:
    rows: list[tuple[str, tuple[str, ...]]] = []
    seen: set[tuple[str, ...]] = set()

    def _add(link_key: str, tps: tuple[str, ...]) -> None:
        key = tuple(sorted(tps))
        if len(tps) < 2 or key in seen:
            return
        seen.add(key)
        rows.append((link_key, tps))

    inventory = getattr(net_env, "inventory", None)
    if isinstance(inventory, dict) and inventory.get("links"):
        for link in inventory["links"]:
            if not isinstance(link, dict):
                continue
            eps: list[str] = []
            for key in ("endpoint_a", "endpoint_b"):
                ep = link.get(key) or {}
                if isinstance(ep, dict):
                    device = str(ep.get("device") or "")
                    iface = str(ep.get("iface") or "")
                    if device and iface:
                        eps.append(f"{device}:{iface}")
            if len(eps) >= 2:
                link_id = str(link.get("link_id") or f"{eps[0]}--{eps[1]}")
                _add(link_id, tuple(eps))

    lab = getattr(net_env, "lab", None)
    if lab is not None and getattr(lab, "machines", None):
        by_link: dict[str, list[str]] = defaultdict(list)
        for machine, stat in lab.machines.items():
            interfaces = getattr(stat, "interfaces", None) or {}
            for intf_num, intf in interfaces.items():
                link_obj = getattr(intf, "link", None)
                link_name = getattr(link_obj, "name", None)
                if not link_name or is_telemetry_link(link_name):
                    continue
                by_link[str(link_name)].append(f"{machine}:eth{intf_num}")
        for name, tps in sorted(by_link.items()):
            _add(name, tuple(tps))

    spec = None
    if hasattr(net_env, "get_lab_spec"):
        spec = net_env.get_lab_spec()
    if spec is not None:
        for index, link in enumerate(getattr(spec, "links", None) or []):
            endpoints = tuple(str(item) for item in (link.endpoints or ()))
            if endpoints:
                _add(f"link-{index}", endpoints)

    return rows


def _intf_sort_key(name: str) -> tuple[int, int, str]:
    match = _INTF_TAIL_RE.search(name)
    if match:
        return (int(match.group(1)), int(match.group(2) or 0), name)
    return (999, 0, name)


def interfaces_for_node(net_env: Any, node: str) -> list[str]:
    names: set[str] = set()
    for _key, tps in iter_link_termination_points(net_env):
        for endpoint in tps:
            device, intf = parse_endpoint(endpoint)
            if device == node and intf:
                names.add(intf)
    return sorted(names, key=_intf_sort_key)


def net_env_backend(net_env: Any) -> str:
    return str(getattr(net_env, "backend", None) or "kathara")


def first_data_interface(net_env: Any, node: str) -> str:
    """Return ``node``'s first data interface in the environment topology.

    Containerlab reserves container ``eth0`` for management, so the data
    ports keep the platform's names (``e1-1`` on SR Linux, ``eth1`` on SONiC
    and Linux nodes). A node missing from the topology gets the platform's
    first port.
    """
    ifaces = interfaces_for_node(net_env, node)
    if ifaces:
        return ifaces[0]
    if net_env_backend(net_env) != "containerlab":
        return "eth0"
    srl = getattr(net_env, "device_profile", None) in (None, "", "nokia_srlinux")
    return "e1-1" if srl else "eth1"


def resolve_default_intf(intf_name: str, net_env: Any, node: str) -> str:
    """Resolve the ``eth0`` placeholder to ``node``'s first data interface.

    Kathara data interfaces start at ``eth0``, so the name stays as given.
    """
    if intf_name != "eth0" or net_env_backend(net_env) != "containerlab":
        return intf_name
    return first_data_interface(net_env, node)


def select_host_interface(net_env: Any, host_name: str, *, last: bool) -> str:
    """Match inject defaults: Containerlab first data port; Kathara first/last."""
    if net_env_backend(net_env) == "containerlab":
        return first_data_interface(net_env, host_name)
    ifaces = interfaces_for_node(net_env, host_name)
    if not ifaces:
        return "eth0"
    return ifaces[-1] if last else ifaces[0]


def canonical_link_name(tps: tuple[str, ...]) -> str:
    """Stable undirected link body: sorted ``node:intf`` TPs joined by ``--``."""
    cleaned: list[str] = []
    for endpoint in tps:
        device, intf = parse_endpoint(str(endpoint))
        if not device or not intf:
            raise ValueError(f"link TP requires node and interface: {endpoint!r}")
        cleaned.append(f"{device}:{intf}")
    if len(cleaned) < 2:
        raise ValueError(f"link requires at least two TPs, got {tps!r}")
    return "--".join(sorted(cleaned))
