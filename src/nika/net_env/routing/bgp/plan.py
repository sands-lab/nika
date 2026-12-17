"""Compile NIKA BGP presets onto an RoutingPlan."""

from __future__ import annotations

import heapq
from collections import defaultdict, deque
from collections.abc import Iterator
from dataclasses import dataclass, replace
from ipaddress import IPv4Network
from itertools import combinations, product
from typing import Any, Literal

from nika.net_env.routing.bgp.config import (
    EBGP_BASE_ASN,
    IBGP_ASN,
    BgpMode,
)
from nika.net_env.routing.bgp.errors import BgpCompileError
from nika.net_env.routing.bgp.policy import BgpPolicyTerm
from nika.net_env.routing.igp.frr import render_frr_conf
from nika.net_env.routing.igp.plan import PlannedNode, RoutingPlan, build_inventory

BgpSessionType = Literal["ibgp", "ebgp"]
BgpRole = Literal["rr", "client", "member", "border", "originator"]


@dataclass(frozen=True)
class BgpSession:
    local_device: str
    remote_device: str
    local_ip: str
    remote_ip: str
    local_asn: int
    remote_asn: int
    session_type: BgpSessionType
    update_source: str | None  # "lo" for iBGP; None for eBGP link IPs
    route_reflector_client: bool = False


@dataclass(frozen=True)
class BgpOriginatedPrefix:
    device: str
    prefix: str  # e.g. 203.0.113.0/24
    ping_address: str  # host address on BGP_ORIGIN_IFACE for reachability checks


@dataclass(frozen=True)
class BgpNodePlan:
    device_name: str
    asn: int
    roles: tuple[str, ...]
    router_id: str
    sessions: tuple[BgpSession, ...]
    originated: tuple[BgpOriginatedPrefix, ...]
    cluster_id: str | None = None
    rov_reject_invalid: bool = False
    rpki_cache: tuple[str, int] | None = None  # (ip, port)
    export_deny_prefixes: tuple[str, ...] = ()
    rtbh_import_policy: bool = False
    ebgp_outbound_route_maps: tuple[tuple[str, str], ...] = ()  # (neighbor_ip, map)
    import_policies: tuple[tuple[str, tuple[BgpPolicyTerm, ...]], ...] = ()

    @property
    def ordered_sessions(self) -> list[BgpSession]:
        return sorted(
            self.sessions, key=lambda peer: (peer.remote_ip, peer.remote_device)
        )

    @property
    def ordered_origins(self) -> list[BgpOriginatedPrefix]:
        return sorted(self.originated, key=lambda origin: origin.prefix)

    def named_imports(self) -> Iterator[tuple[str, str, tuple[BgpPolicyTerm, ...]]]:
        """All vendors bind the same ordered policy names to the same neighbors."""
        for index, (neighbor, terms) in enumerate(self.import_policies):
            yield neighbor, f"NC-IN-{index}", terms

    def session_policies(
        self, site: BgpCustomerSite | None, *, default_import: str
    ) -> Iterator[tuple[BgpSession, str, str]]:
        """Bind native import and export filters for IOS XR and RouterOS.

        Both propagate customer routes internally via their default import
        policy. Only the provider's partner session exports them externally.
        """
        imports = {peer: name for peer, name, _ in self.named_imports()}
        for session in self.ordered_sessions:
            outbound = "BGP-OUT"
            if site and session.session_type == "ibgp":
                outbound = default_import
            elif (
                site
                and self.device_name == site.provider
                and session.remote_ip == site.partner_ip
            ):
                outbound = "CUSTOMER-OUT"
            yield session, imports.get(session.remote_ip, default_import), outbound


# Address block of the customer site in plain eBGP labs.
CUSTOMER_PREFIX = "198.51.110.0/24"


@dataclass(frozen=True)
class BgpCustomerSite:
    """Customer single-homed to ``provider`` whose route only ``partner`` learns.

    The customer uses the web service of the partner's AS. At the customer's
    request ("announce only to this neighbor", a common provider action
    community), the provider announces the customer prefix on its session to
    ``partner`` and nowhere else; the partner AS keeps it internal. The
    partner AS therefore reaches the customer only over that one session.
    """

    host_name: str
    provider: str
    partner: str
    provider_ip: str  # provider address on the provider-partner link
    partner_ip: str
    partner_asn: int
    prefix: str
    gateway: str
    address: str
    service_address: str  # business service of the partner AS

    def provider_interface(self, node: PlannedNode) -> str:
        if node.device_name != self.provider:
            raise ValueError(
                f"{node.device_name} is not the provider for {self.host_name}"
            )
        return f"eth{max(int(interface.name[3:]) for interface in node.interfaces) + 1}"


@dataclass(frozen=True)
class BgpPlan:
    mode: BgpMode
    topology_name: str
    nodes: tuple[BgpNodePlan, ...]
    sessions: tuple[BgpSession, ...]
    originated: tuple[BgpOriginatedPrefix, ...]
    # Verify helpers
    expect_reachable: tuple[tuple[str, str], ...]  # (observer_device, prefix)
    deny_prefixes: tuple[str, ...]
    inventory: dict[str, Any]
    customer_site: BgpCustomerSite | None = None

    def customer_interface(self, node: PlannedNode) -> str | None:
        """The provider's next data interface for the customer attachment."""
        if (
            self.customer_site is None
            or node.device_name != self.customer_site.provider
        ):
            return None
        return self.customer_site.provider_interface(node)

    def stub_interfaces(self) -> dict[str, tuple[str, ...]]:
        """Router addresses (``address/len``) on stub links outside the routing config.

        These connected prefixes come from lab startup, not from the FRR
        config, yet BGP may originate them (the customer site's link).
        """
        site = self.customer_site
        if site is None:
            return {}
        plen = site.prefix.rsplit("/", 1)[1]
        return {site.provider: (f"{site.gateway}/{plen}",)}


def _devices(routing_plan: RoutingPlan) -> list[str]:
    return sorted(node.device_name for node in routing_plan.nodes)


def _loopbacks(routing_plan: RoutingPlan) -> dict[str, str]:
    return {node.device_name: node.loopback for node in routing_plan.nodes}


def _ibgp_pair(
    left: str, right: str, loopbacks: dict[str, str], asn: int, *, client: bool
) -> Iterator[BgpSession]:
    """Emit both directions. Only the right-hand reflector marks its peer as a client."""
    for local, remote, reflects in ((left, right, False), (right, left, client)):
        yield BgpSession(
            local_device=local,
            remote_device=remote,
            local_ip=loopbacks[local],
            remote_ip=loopbacks[remote],
            local_asn=asn,
            remote_asn=asn,
            session_type="ibgp",
            update_source="lo",
            route_reflector_client=reflects,
        )


def index_routes(
    devices: list[str],
    sessions: tuple[BgpSession, ...],
    originated: tuple[BgpOriginatedPrefix, ...],
) -> tuple[dict[str, list[BgpSession]], dict[str, list[BgpOriginatedPrefix]]]:
    by_dev_sessions: dict[str, list[BgpSession]] = {d: [] for d in devices}
    for sess in sessions:
        by_dev_sessions[sess.local_device].append(sess)
    by_dev_orig: dict[str, list[BgpOriginatedPrefix]] = {d: [] for d in devices}
    for pref in originated:
        by_dev_orig[pref.device].append(pref)
    return by_dev_sessions, by_dev_orig


def compile_ibgp_rr(routing_plan: RoutingPlan) -> BgpPlan:
    devices = _devices(routing_plan)
    loopbacks = _loopbacks(routing_plan)
    n = len(devices)
    rr_n = min(2, n)
    rrs = devices[:rr_n]
    clients = devices[rr_n:]
    cluster_id = loopbacks[rrs[0]]

    # Edge originators: last min(3, n) devices; one /24 each (lab TEST-NET range).
    edge_n = min(3, n)
    edges = devices[-edge_n:]
    originated: list[BgpOriginatedPrefix] = []
    for index, device in enumerate(edges):
        # 203.0.113.0/24, 203.0.114.0/24, 203.0.115.0/24
        prefix = IPv4Network(f"203.0.{113 + index}.0/24")
        ping = str(prefix.network_address + 1)
        originated.append(
            BgpOriginatedPrefix(device=device, prefix=str(prefix), ping_address=ping)
        )

    sessions: list[BgpSession] = []
    for left, right in combinations(rrs, 2):
        sessions.extend(_ibgp_pair(left, right, loopbacks, IBGP_ASN, client=False))
    for client, rr in product(clients, rrs):
        sessions.extend(_ibgp_pair(client, rr, loopbacks, IBGP_ASN, client=True))

    sessions_t = tuple(sessions)
    originated_t = tuple(originated)
    by_dev_sessions, by_dev_orig = index_routes(devices, sessions_t, originated_t)

    nodes: list[BgpNodePlan] = []
    for device in devices:
        roles: list[str] = []
        if device in rrs:
            roles.append("rr")
        if device in clients:
            roles.append("client")
        if by_dev_orig[device]:
            roles.append("originator")
        nodes.append(
            BgpNodePlan(
                device_name=device,
                asn=IBGP_ASN,
                roles=tuple(roles) or ("member",),
                router_id=loopbacks[device],
                sessions=tuple(by_dev_sessions[device]),
                originated=tuple(by_dev_orig[device]),
                cluster_id=cluster_id if device in rrs else None,
            )
        )

    # Observers: a non-originator RR client (or RR) should see each originated prefix.
    observers = [d for d in devices if d not in {o.device for o in originated_t}]
    if not observers:
        observers = devices[:1]
    expect: list[tuple[str, str]] = []
    for pref in originated_t:
        observer = next((o for o in observers if o != pref.device), observers[0])
        expect.append((observer, pref.prefix))

    return build_plan(
        mode="ibgp_rr",
        topology_name=routing_plan.topology_name,
        nodes=nodes,
        sessions=sessions_t,
        originated=originated_t,
        expect_reachable=tuple(expect),
        deny_prefixes=("10.0.0.0/8", "10.255.0.0/16"),
    )


def _connected_as_members(
    routing_plan: RoutingPlan, count: int
) -> dict[int, list[str]]:
    """Partition a connected topology into deterministic connected AS regions."""
    devices = _devices(routing_plan)
    graph: dict[str, list[str]] = {device: [] for device in devices}
    for link in routing_plan.links:
        graph[link.endpoint_a].append(link.endpoint_b)
        graph[link.endpoint_b].append(link.endpoint_a)
    for neighbors in graph.values():
        neighbors.sort()

    def distances(source: str) -> dict[str, int]:
        result = {source: 0}
        queue = [source]
        for node in queue:
            for neighbor in graph[node]:
                if neighbor not in result:
                    result[neighbor] = result[node] + 1
                    queue.append(neighbor)
        return result

    first_distances = distances(devices[0])
    if len(first_distances) != len(devices):
        raise BgpCompileError(
            "eBGP preset requires a connected topology.",
            topology=routing_plan.topology_name,
        )

    seeds = [devices[0]]
    distance_cache = {devices[0]: first_distances}
    while len(seeds) < count:
        candidates = []
        for device in devices:
            if device in seeds:
                continue
            nearest = min(distance_cache[seed][device] for seed in seeds)
            candidates.append((-nearest, device))
        _, seed = min(candidates)
        seeds.append(seed)
        distance_cache[seed] = distances(seed)

    # Multi-source expansion records a same-AS predecessor for every assigned
    # node, so each resulting region is connected by construction.
    frontier: list[tuple[int, int, str]] = []
    for index, seed in enumerate(seeds):
        heapq.heappush(frontier, (0, index, seed))
    owner: dict[str, int] = {}
    while frontier:
        distance, seed_index, device = heapq.heappop(frontier)
        if device in owner:
            continue
        owner[device] = seed_index
        for neighbor in graph[device]:
            if neighbor not in owner:
                heapq.heappush(frontier, (distance + 1, seed_index, neighbor))

    return {
        EBGP_BASE_ASN + index: sorted(
            device for device, assigned in owner.items() if assigned == index
        )
        for index in range(count)
    }


def compile_ebgp(routing_plan: RoutingPlan) -> BgpPlan:
    devices = _devices(routing_plan)
    loopbacks = _loopbacks(routing_plan)
    as_count = min(3, len(devices))
    members = _connected_as_members(routing_plan, as_count)
    assigned = sorted(device for group in members.values() for device in group)
    if assigned != devices:
        raise BgpCompileError(
            "eBGP AS membership must assign every device exactly once.",
            topology=routing_plan.topology_name,
        )
    asn_of: dict[str, int] = {}
    for asn, group in sorted(members.items()):
        for device in group:
            asn_of[device] = asn

    sessions: list[BgpSession] = []
    border: set[str] = set()
    for link in routing_plan.links:
        a, b = link.endpoint_a, link.endpoint_b
        if asn_of[a] == asn_of[b]:
            continue
        border.update((a, b))
        for local, remote, local_ip, remote_ip in (
            (a, b, link.address_a, link.address_b),
            (b, a, link.address_b, link.address_a),
        ):
            sessions.append(
                BgpSession(
                    local_device=local,
                    remote_device=remote,
                    local_ip=local_ip,
                    remote_ip=remote_ip,
                    local_asn=asn_of[local],
                    remote_asn=asn_of[remote],
                    session_type="ebgp",
                    update_source=None,
                )
            )

    # One deterministic route reflector per AS keeps session growth linear.
    route_reflectors: dict[int, str] = {}
    for asn, group in sorted(members.items()):
        ordered = sorted(group)
        reflector = ordered[0]
        route_reflectors[asn] = reflector
        for client in ordered[1:]:
            sessions.extend(_ibgp_pair(client, reflector, loopbacks, asn, client=True))
    # Originate on last border in each AS; fallback to last member.
    # One /24 per AS: 198.51.100.0/24, 198.51.101.0/24, 198.51.102.0/24.
    originated: list[BgpOriginatedPrefix] = []
    asn_list = sorted(members)
    for index, asn in enumerate(asn_list):
        group = members[asn]
        borders_in = sorted(d for d in group if d in border)
        origin = borders_in[-1] if borders_in else group[-1]
        # Build /24 as 198.51.(100+index).0/24
        prefix = IPv4Network(f"198.51.{100 + index}.0/24")
        ping = str(prefix.network_address + 1)
        originated.append(
            BgpOriginatedPrefix(device=origin, prefix=str(prefix), ping_address=ping)
        )

    sessions_t = tuple(sessions)
    originated_t = tuple(originated)
    by_dev_sessions, by_dev_orig = index_routes(devices, sessions_t, originated_t)

    nodes: list[BgpNodePlan] = []
    for device in devices:
        roles: list[str] = ["member"]
        reflector = route_reflectors[asn_of[device]]
        roles.append("rr" if device == reflector else "client")
        if device in border:
            roles.append("border")
        if by_dev_orig[device]:
            roles.append("originator")
        nodes.append(
            BgpNodePlan(
                device_name=device,
                asn=asn_of[device],
                roles=tuple(roles),
                router_id=loopbacks[device],
                sessions=tuple(by_dev_sessions[device]),
                originated=tuple(by_dev_orig[device]),
                cluster_id=loopbacks[device] if device == reflector else None,
            )
        )

    # A direct eBGP peer provides a deterministic cross-AS baseline target.
    expect: list[tuple[str, str]] = []
    for pref in originated_t:
        peers = sorted(
            (
                session
                for session in by_dev_sessions[pref.device]
                if session.session_type == "ebgp"
            ),
            key=lambda s: s.remote_device,
        )
        if peers:
            expect.append((peers[0].remote_device, pref.prefix))

    if as_count > 1 and not border:
        raise BgpCompileError(
            "eBGP preset found no cross-AS links for this partition; "
            "cannot build eBGP sessions.",
            topology=routing_plan.topology_name,
        )

    return build_plan(
        mode="ebgp",
        topology_name=routing_plan.topology_name,
        nodes=nodes,
        sessions=sessions_t,
        originated=originated_t,
        expect_reachable=tuple(expect),
        deny_prefixes=("10.0.0.0/8", "10.255.0.0/16"),
    )


def _customer_session(plan: BgpPlan) -> BgpSession | None:
    """The provider-to-partner session that carries the customer route.

    The partner is an AS the provider's AS meets at a single interconnect when
    there is one (otherwise at several). The customer prefers a provider PoP
    that hosts its AS's business prefix.
    """
    ebgp = [s for s in plan.sessions if s.session_type == "ebgp"]
    if not ebgp:
        return None
    links_per_as_pair: dict[tuple[int, int], int] = {}
    for sess in ebgp:
        pair = (
            min(sess.local_asn, sess.remote_asn),
            max(sess.local_asn, sess.remote_asn),
        )
        links_per_as_pair[pair] = links_per_as_pair.get(pair, 0) + 1
    originators = {o.device for o in plan.originated}

    def rank(sess: BgpSession) -> tuple:
        pair = (
            min(sess.local_asn, sess.remote_asn),
            max(sess.local_asn, sess.remote_asn),
        )
        # Each direction of a session is listed once.
        sole = 0 if links_per_as_pair[pair] == 2 else 1
        provider_hosts = 0 if sess.remote_device in originators else 1
        either_hosts = (
            0
            if sess.local_device in originators or sess.remote_device in originators
            else 1
        )
        return (
            sole,
            provider_hosts,
            either_hosts,
            sess.local_device,
            sess.remote_device,
            sess.remote_ip,
        )

    # ``local`` is the partner side; ``remote`` the provider of the customer.
    return min(ebgp, key=rank)


def with_customer_site(plan: BgpPlan) -> BgpPlan:
    sess = _customer_session(plan)
    asn_of = {node.device_name: node.asn for node in plan.nodes}
    if sess is None:
        return plan
    partner_asn = asn_of[sess.local_device]
    service = next(
        (o for o in plan.originated if asn_of[o.device] == partner_asn), None
    )
    if service is None:
        return plan
    net = IPv4Network(CUSTOMER_PREFIX)
    site = BgpCustomerSite(
        host_name=f"cust_{sess.remote_device}",
        provider=sess.remote_device,
        partner=sess.local_device,
        provider_ip=sess.remote_ip,
        partner_ip=sess.local_ip,
        partner_asn=partner_asn,
        prefix=str(net),
        gateway=str(net.network_address + 1),
        address=str(net.network_address + 10),
        service_address=service.ping_address,
    )
    inventory = dict(plan.inventory)
    inventory["customer_site"] = {
        "host": site.host_name,
        "provider": site.provider,
        "partner": site.partner,
        "provider_ip": site.provider_ip,
        "partner_ip": site.partner_ip,
        "prefix": site.prefix,
        "address": site.address,
        "service_address": site.service_address,
    }
    return replace(plan, customer_site=site, inventory=inventory)


def scope_igp_to_bgp_as(
    routing_plan: RoutingPlan, bgp_plan: BgpPlan | None
) -> RoutingPlan:
    """Make AS-boundary links passive in the IGP and re-render its config."""
    if bgp_plan is None or bgp_plan.mode != "ebgp":
        return routing_plan
    asn_of = {node.device_name: node.asn for node in bgp_plan.nodes}
    scoped_nodes: list[PlannedNode] = []
    boundary_links: set[str] = set()
    for node in routing_plan.nodes:
        interfaces = []
        for interface in node.interfaces:
            boundary = asn_of[node.device_name] != asn_of[interface.peer_device]
            if boundary:
                boundary_links.add(interface.link_id)
            interfaces.append(replace(interface, passive=interface.passive or boundary))
        interfaces_t = tuple(interfaces)
        draft = replace(node, interfaces=interfaces_t, frr_conf="")
        scoped_nodes.append(
            replace(
                draft,
                frr_conf=render_frr_conf(
                    draft, igp=routing_plan.igp, interfaces=interfaces_t
                ),
            )
        )
    nodes_t = tuple(scoped_nodes)
    inventory = build_inventory(
        topology_name=routing_plan.topology_name,
        igp=routing_plan.igp,
        metric_strategy=routing_plan.metric_strategy,
        constant_metric=routing_plan.constant_metric,
        nodes=nodes_t,
        links=routing_plan.links,
    )
    inventory["igp_scope"] = "per_as"
    inventory["igp_passive_boundary_links"] = sorted(boundary_links)
    return replace(routing_plan, nodes=nodes_t, inventory=inventory)


def build_plan(
    *,
    mode: BgpMode,
    topology_name: str,
    nodes: list[BgpNodePlan],
    sessions: tuple[BgpSession, ...],
    originated: tuple[BgpOriginatedPrefix, ...],
    expect_reachable: tuple[tuple[str, str], ...],
    deny_prefixes: tuple[str, ...],
    profile: dict[str, Any] | None = None,
) -> BgpPlan:
    inventory: dict[str, Any] = {
        "bgp_mode": mode,
        "topology_name": topology_name,
        "nodes": [
            {
                "device": n.device_name,
                "asn": n.asn,
                "roles": list(n.roles),
                "router_id": n.router_id,
                "cluster_id": n.cluster_id,
                "session_count": len(n.sessions),
                "originated": [o.prefix for o in n.originated],
            }
            for n in sorted(nodes, key=lambda item: item.device_name)
        ],
        "sessions": [
            {
                "local_device": s.local_device,
                "remote_device": s.remote_device,
                "local_ip": s.local_ip,
                "remote_ip": s.remote_ip,
                "local_asn": s.local_asn,
                "remote_asn": s.remote_asn,
                "session_type": s.session_type,
                "update_source": s.update_source,
                "route_reflector_client": s.route_reflector_client,
            }
            for s in sorted(
                sessions,
                key=lambda item: (
                    item.local_device,
                    item.remote_device,
                    item.remote_ip,
                ),
            )
        ],
        "originated": [
            {
                "device": o.device,
                "prefix": o.prefix,
                "ping_address": o.ping_address,
            }
            for o in sorted(originated, key=lambda item: (item.device, item.prefix))
        ],
        "expect_reachable": [
            {"observer": obs, "prefix": pref} for obs, pref in sorted(expect_reachable)
        ],
        "deny_prefixes": list(deny_prefixes),
    }
    if profile:
        inventory.update(profile)
    return BgpPlan(
        mode=mode,
        topology_name=topology_name,
        nodes=tuple(nodes),
        sessions=sessions,
        originated=originated,
        expect_reachable=expect_reachable,
        deny_prefixes=deny_prefixes,
        inventory=inventory,
    )


def ebgp_topology(
    plan: BgpPlan, asn_of: dict[str, int]
) -> tuple[dict[int, list[str]], dict[str, list[BgpSession]], dict[int, set[int]]]:
    """Index members, external peers and AS adjacency for policy overlays."""
    members: dict[int, list[str]] = defaultdict(list)
    for device, asn in asn_of.items():
        members[asn].append(device)
    for asn in members:
        members[asn].sort()

    ebgp_by_local: dict[str, list[BgpSession]] = defaultdict(list)
    as_adj: dict[int, set[int]] = defaultdict(set)
    for sess in plan.sessions:
        if sess.session_type != "ebgp":
            continue
        ebgp_by_local[sess.local_device].append(sess)
        as_adj[sess.local_asn].add(sess.remote_asn)
    return members, ebgp_by_local, as_adj


def as_reachable(as_adj: dict[int, set[int]], source: int) -> set[int]:
    seen = {source}
    queue: deque[int] = deque([source])
    while queue:
        current = queue.popleft()
        for neighbor in as_adj.get(current, ()):
            if neighbor not in seen:
                seen.add(neighbor)
                queue.append(neighbor)
    return seen
