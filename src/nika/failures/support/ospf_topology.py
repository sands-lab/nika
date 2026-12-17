"""OSPF router links, cut edges and non-backbone area membership."""

import ipaddress
import re
from collections import Counter, defaultdict
from collections.abc import Iterator

from nika.failures.rca import UnresolvedRootCauseError
from nika.failures.rca.inventory import (
    interface_on,
    iter_link_termination_points,
    parse_endpoint,
)
from nika.failures.support.benchmark_targets import hosts_behind_router
from nika.failures.support.ospf_config import ospf_interface_areas, ospf_networks


def ospf_router_links(net_env) -> list[tuple[tuple[str, str], tuple[str, str]]]:
    """Two-endpoint router-router links ``((a, ia), (b, ib))`` from the topology."""
    routers = set(net_env.routers or [])
    plan = getattr(net_env, "plan", None)
    active = None
    if plan is not None:
        from nika.net_env.routing.igp.ifaces import srl_e1_name
        from nika.net_env.routing.igp.plan import active_igp_links

        if plan.igp != "ospf":
            return []
        router_iface = getattr(net_env, "router_iface", srl_e1_name)

        def endpoint(node, interface):
            if net_env.backend == "containerlab":
                interface = router_iface(interface)
            return node, interface

        active = {
            frozenset(
                (
                    endpoint(link.endpoint_a, link.iface_a),
                    endpoint(link.endpoint_b, link.iface_b),
                )
            )
            for link in active_igp_links(plan)
        }
    links = []
    for _, tps in iter_link_termination_points(net_env):
        ends = [(n, i) for n, i in map(parse_endpoint, tps) if n and i]
        if len(ends) != 2:
            continue
        left, right = ends
        if left[0] == right[0] or left[0] not in routers or right[0] not in routers:
            continue
        if active is None or frozenset(ends) in active:
            links.append((left, right))
    return links


def _cut_edges(net_env):
    """Map each eligible interface to its peer and leaf router in one traversal."""
    links = ospf_router_links(net_env)
    degree = Counter(node for pair in links for node, _ in pair)
    edges = {}
    for pair in links:
        for local, peer in (pair, pair[::-1]):
            if degree[local[0]] == 1:
                edges[local] = (peer, local[0])
            elif degree[peer[0]] == 1:
                edges[local] = (peer, peer[0])
    return edges


def ospf_cut_edge_interfaces(net_env) -> list[tuple[str, str]]:
    return sorted(_cut_edges(net_env))


def ospf_stub_router(net_env, host: str, intf: str) -> str | None:
    edge = _cut_edges(net_env).get((host, intf))
    return edge[1] if edge else None


def ospf_host_cut_edges(net_env, *, branches=None) -> list[tuple[str, str]]:
    """Select cut edges serving hosts, optionally within a single listed branch."""
    targets = []
    serving = {}
    for local, (peer, leaf) in sorted(_cut_edges(net_env).items()):
        if leaf not in serving:
            serving[leaf] = bool(hosts_behind_router(net_env, leaf))
        if serving[leaf] and (
            branches is None
            or any({local[0], peer[0]} <= members for members in branches)
        ):
            targets.append(local)
    return targets


def ospf_link_peer(net_env, host: str, intf: str) -> tuple[str, str] | None:
    """The router on the other end of ``host:intf``, if the link is router-router."""
    for (left, left_intf), (right, right_intf) in ospf_router_links(net_env):
        if (left, left_intf) == (host, intf):
            return right, right_intf
        if (right, right_intf) == (host, intf):
            return left, left_intf
    return None


def ospf_endpoint_resources(net_env, host: str, intf: str):
    local = interface_on(net_env, host, intf)
    if not local.node or not local.name:
        raise UnresolvedRootCauseError(f"Missing OSPF interface for {host}:{intf}")
    peer = ospf_link_peer(net_env, local.node, local.name)
    if peer is None:
        raise UnresolvedRootCauseError(f"No OSPF peer for {local.node}:{local.name}")
    return [local, interface_on(net_env, *peer)]


def _area_bindings(net_env) -> dict[str, set[tuple[str, str]]]:
    from nika.net_env.native_routers import router_sketches

    bindings = {}
    design = getattr(net_env, "routing_design", None)
    for host, (config, startup) in router_sketches(net_env).items():
        router = design.routers.get(host) if design is not None else None
        addresses = (
            [interface.address for interface in router.interfaces]
            if router is not None
            else re.findall(r"ip addr add ([0-9./]+) dev", startup)
        )
        networks = ospf_networks(config)
        interface_areas = dict(ospf_interface_areas(config))
        if router is not None:
            networks += [
                (
                    str(ipaddress.ip_interface(interface.address).network),
                    interface_areas[interface.name],
                )
                for interface in router.interfaces
                if interface.name in interface_areas
            ]
        bindings[host] = {
            (
                str(address.network),
                str(ipaddress.IPv4Address(int(area) if area.isdigit() else area)),
            )
            for address in map(ipaddress.IPv4Interface, addresses)
            for network, area in networks
            if address.ip in ipaddress.IPv4Network(network)
        }
    return bindings


def _components(hosts: dict[str, set[str]]) -> Iterator[tuple[set[str], set[str]]]:
    """Walk each shared prefix once, starting with the lowest unvisited router."""
    neighbors: dict[str, set[str]] = defaultdict(set)
    for host, prefixes in hosts.items():
        for prefix in prefixes:
            neighbors[prefix].add(host)
    remaining = set(hosts)
    for seed in sorted(hosts):
        if seed not in remaining:
            continue
        remaining.remove(seed)
        pending = [seed]
        members = {seed}
        networks = set()
        while pending:
            for prefix in hosts[pending.pop()] - networks:
                networks.add(prefix)
                new = neighbors[prefix] & remaining
                pending.extend(new)
                members.update(new)
                remaining.difference_update(new)
        yield members, networks


def ospf_area_peers(net_env, host: str) -> set[str]:
    """Routers in a connected component of an area that ``host`` belongs to.

    Router LSAs stay within one connected component of an area. Separate
    branches can reuse the same numeric area ID.
    """
    bindings = _area_bindings(net_env)
    peers: set[str] = set()
    for area in {area for _, area in bindings.get(host, ())}:
        members = {
            router: {prefix for prefix, a in rows if a == area}
            for router, rows in bindings.items()
        }
        for component, _ in _components({r: p for r, p in members.items() if p}):
            if host in component:
                peers |= component
    return peers - {host}


def ospf_area_branches(net_env) -> dict[tuple[str, str], dict]:
    """Non-backbone components with exactly one ABR and an exact prefix cover."""
    bindings = _area_bindings(net_env)
    backbone = set()
    areas: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for host, rows in bindings.items():
        for prefix, area in rows:
            if area == "0.0.0.0":
                backbone.add(host)
            else:
                areas[area][host].add(prefix)
    result = {}
    interfaces = None
    for area in sorted(areas):
        for component, prefixes in _components(areas[area]):
            abrs = component & backbone
            if len(abrs) != 1 or len(component) == len(bindings):
                continue
            observers = sorted(bindings.keys() - component)
            if interfaces is None:
                interfaces = {node: set() for node in bindings}
                for pair in ospf_router_links(net_env):
                    for node, intf in pair:
                        if node in interfaces:
                            interfaces[node].add(intf)
            (host,) = abrs
            result[host, area] = {
                "area": area,
                "members": sorted(component),
                "observers": observers,
                "prefixes": sorted(prefixes),
                "ranges": [
                    str(p)
                    for p in ipaddress.collapse_addresses(
                        ipaddress.IPv4Network(p) for p in prefixes
                    )
                ],
                "interfaces": {
                    node: sorted(ports) for node, ports in interfaces.items()
                },
                "backbone_observer": next(
                    (
                        r
                        for r in observers
                        if all(a == "0.0.0.0" for _, a in bindings[r])
                    ),
                    None,
                ),
            }
    return result


def validate_cut_edge(cls, ctx, inject, message):
    from nika.failures.support.benchmark_targets import require_node_capability

    host, intf = inject.get("host_name"), inject.get("intf_name")
    require_node_capability(ctx, cls.root_cause_name, host, "ospf")
    if (host, intf) not in cls._targets(ctx.net_env):
        raise ValueError(message)
