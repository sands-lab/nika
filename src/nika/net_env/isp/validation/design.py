"""ISP routing design model, healthy/outage contracts, and vendor controls."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import replace
from functools import cached_property, partial
from ipaddress import IPv4Network
from itertools import permutations
from typing import Any

from nika.net_env.contract import (
    AdjacencyExpectation,
    BgpRouteExpectation,
    NetworkEntity,
    TrafficSelector,
    ValidationContract,
    ValidationIntent,
)
from nika.net_env.experiment_spec import (
    RoutingMutation,
    RoutingRuntimeMutation,
    ScenarioIncident,
)
from nika.net_env.isp.contract import bgp_adjacency_intents
from nika.net_env.routing.igp.config import IgpProtocol
from nika.net_env.routing.igp.frr import ISIS_PROCESS
from nika.net_env.routing.igp.ifaces import clab_eth_name
from nika.net_env.routing.igp.plan import (
    PlannedLink,
    RoutingPlan,
    active_igp_links,
    igp_components,
    shortest_paths_from,
)
from nika.net_env.synthesis.changes import DesignChange
from nika.net_env.synthesis.netlab_plan import analysis_device
from nika.net_env.synthesis.requirements import (
    IsisPathsRequirement,
    OspfPathsRequirement,
    adjacency_addresses,
    link_state_paths_intents,
)
from nika.platforms.srlinux.common import srl_e1_name


def endpoints(intent: ValidationIntent) -> tuple[NetworkEntity, NetworkEntity]:
    if intent.source is None or intent.destination is None:
        raise ValueError(f"Missing endpoints in intent {intent.id}")
    return intent.source, intent.destination


def endpoint_names(intent: ValidationIntent) -> tuple[str, str]:
    source, destination = endpoints(intent)
    return source.name, destination.name


def icmp_intent(
    intent_id: str,
    description: str,
    source: NetworkEntity,
    destination: NetworkEntity,
    *,
    reachable: bool = True,
) -> ValidationIntent:
    return ValidationIntent(
        id=intent_id,
        description=description,
        property="reachability" if reachable else "isolation",
        expected="reachable" if reachable else "unreachable",
        source=source,
        destination=destination,
        traffic=TrafficSelector(protocol="icmp", round_trip=True),
    )


def _surviving_components(plan: RoutingPlan, removed):
    remaining = tuple(link for link in plan.links if link.link_id not in removed)
    return igp_components(replace(plan, links=remaining))


def _outage_link(env, links, components, declared_down) -> PlannedLink:
    """Prefer the benchmark target, retaining iBGP transport for overlay checks."""
    candidates = links
    if declared_down:
        target = declared_down["inject"]
        interface = target["intf_name"]
        if env.backend == "containerlab":
            interface = "eth" + str(int(interface[3:]) - 1)
        candidates = [
            link
            for link in links
            if (target["host_name"], interface)
            in {(link.endpoint_a, link.iface_a), (link.endpoint_b, link.iface_b)}
        ]
        if len(candidates) != 1:
            raise ValueError(
                "Benchmark link-down target must resolve to one active IGP link"
            )
    if not env.bgp_plan:
        return candidates[0]
    for link in candidates:
        if _surviving_components(env.plan, {link.link_id}) == components:
            return link
    raise ValueError("BGP overlay experiment requires a redundant intra-AS IGP link")


def _link_adjacencies(link: PlannedLink, igp: IgpProtocol, nodes):
    """Preserve both directed adjacencies on each physical link, even in parallel."""
    a = link.endpoint_a, link.address_a, link.iface_a
    b = link.endpoint_b, link.address_b, link.iface_b
    for (left, local, local_port), (right, remote, remote_port) in ((a, b), (b, a)):
        yield ValidationIntent(
            id=f"adj.{left}.{right}.{local.replace('.', '-')}",
            description="The declared OSPF adjacency must be Full."
            if igp == "ospf"
            else "The declared Level-2 IS-IS adjacency must be Up.",
            property="adjacency",
            expected="established",
            adjacency=AdjacencyExpectation(
                protocol=igp,
                isis_level=2 if igp == "isis" else None,
                local_node=left,
                remote_node=right,
                local_address=local,
                remote_address=remote,
                ospf_area="0.0.0.0" if igp == "ospf" else None,
                local_interface=local_port if igp == "isis" else None,
                remote_interface=remote_port if igp == "isis" else None,
                local_router_id=nodes[left].router_id,
                remote_router_id=nodes[right].router_id,
            ),
        )


def _bgp_intents(env):
    bgp = env.bgp_plan
    yield from bgp_adjacency_intents(bgp, verify_rr_roles=True)
    info = bgp.inventory
    excluded = set(info.get("leak_prefixes", ())) if env.rpki else set()
    origins = [o for o in bgp.originated if o.prefix not in excluded]
    entities = {
        o: NetworkEntity(kind="node", name=o.device, address=o.ping_address)
        for o in origins
    }
    for source, target in permutations(origins, 2):
        if source == target:
            continue
        yield icmp_intent(
            f"business.{source.device}.{target.device}",
            "Originally announced business endpoints must communicate through the original BGP overlay.",
            entities[source],
            entities[target],
        )
    if site := bgp.customer_site:
        asn = {n.device_name: n.asn for n in bgp.nodes}
        customer = NetworkEntity(kind="node", name=site.provider, address=site.gateway)
        for origin in origins:
            partner = origin.ping_address == site.service_address
            if not partner and asn[origin.device] in {
                asn[site.provider],
                asn[site.partner],
            }:
                continue
            yield icmp_intent(
                f"customer.{origin.device}.{site.provider}",
                "Only the partner AS reaches the customer, over its session with the provider."
                if partner
                else "Only the partner AS learns the customer prefix.",
                entities[origin],
                customer,
                reachable=partner,
            )
    if env.rpki:
        for role in ("rov_observer", "non_rov_observer"):
            for prefix in info["leak_prefixes"]:
                yield ValidationIntent(
                    id=f"rpki.{role}.{prefix.replace('/', '-')}",
                    description="The router must accept no route from the original dormant unauthorized origin.",
                    property="bgp_route",
                    expected="absent",
                    bgp_route=BgpRouteExpectation(
                        node=info[role],
                        prefix=prefix,
                        origin_asn=info["leaker_asn"],
                        present=False,
                        selected=False,
                    ),
                )
    if getattr(env, "rtbh", False):
        prefix = info["target_prefix"]
        node = info["rtbh_provider_device"]
        (originated,) = [o for o in bgp.originated if o.prefix == prefix]
        # An addressed inter-AS attachment supplies a return path through
        # that AS's original passive IGP subnet announcement.
        address = min(
            s.local_ip
            for s in bgp.sessions
            if s.local_device == node
            and s.remote_asn == info["legitimate_origin_asn"]
            and s.session_type == "ebgp"
        )
        yield icmp_intent(
            "rtbh.provider." + prefix.replace("/", "-"),
            "Original policy-defined forwarding behavior.",
            NetworkEntity(kind="node", name=node, address=address),
            NetworkEntity(
                kind="node", name=originated.device, address=originated.ping_address
            ),
        )


def _paths_by_destination(graph, origins):
    """Group symmetric IGP probes into trees, keeping the requested directions."""
    # A single tree rooted at a shared anchor covers both directions of every
    # spoke. Subsequent trees only need pairs not resolved by earlier roots.
    peers = defaultdict(set)
    for destination, sources in origins.items():
        for source in sources:
            peers[destination].add(source)
            peers[source].add(destination)
    paths = {node: [] for node in sorted(origins)}
    for root in sorted(peers, key=lambda node: -len(peers[node])):
        if not peers[root]:
            continue
        for peer, routes in shortest_paths_from(graph, root, peers[root]).items():
            peers[peer].discard(root)
            if root in origins.get(peer, ()):
                paths[peer].extend(routes)
            if peer != root and peer in origins.get(root, ()):
                paths[root].extend(route[::-1] for route in routes)
    return {node: tuple(sorted(routes)) for node, routes in paths.items()}


class IspRoutingDesign:
    """The authored probes and paths shared by healthy and fault states of one deployment."""

    def __init__(
        self,
        env,
        scenario: str,
        cases: list[dict[str, Any]],
        *,
        preserve_ibgp_transport: bool = False,
        extra_probe_builder: Callable[
            [Any, list[dict[str, Any]], dict[str, NetworkEntity]],
            Iterable[ValidationIntent],
        ]
        | None = None,
    ):
        self.env, self.scenario = env, scenario
        plan = env.plan
        self.nodes = {n.device_name: n for n in plan.nodes}
        self.components = igp_components(plan)
        self.links = sorted(active_igp_links(plan), key=lambda link: link.link_id)
        self.declared_down = next(
            (c for c in cases if c["failure"] == "link_down"), None
        )
        self.outage = _outage_link(env, self.links, self.components, self.declared_down)
        self.source = {
            "basis": (
                "RFC 1195 single-level IS-IS SPF and RFC 5305 wide metrics"
                if plan.igp == "isis"
                else "RFC 2328 OSPF adjacency and graph reachability"
            )
            + "; existing benchmark protocol profile and prefix ownership",
            "benchmark_cases": cases,
            "scope": f"Directed physical {plan.igp.upper()} adjacencies, bidirectional anchor-to-router loopback connectivity and exact ECMP paths in healthy and declared failure states; no all-pairs claim",
            "synthesis": f"NetComplete completes active {plan.igp.upper()} interface metrics; AS boundaries, RR roles and existing BGP policies remain fixed sketch inputs",
        }
        # Probes remain fixed even when a partition isolates the original anchor.
        anchor = min(self.nodes)
        pairs = {(anchor, other) for other in self.nodes if other != anchor}
        sources = {node: set() for node in self.nodes}
        for root, *others in self.components:
            for node in others:
                pairs.add((root, node))
                sources[root].add(node)
                sources[node].add(root)
        self.loopbacks = {
            name: NetworkEntity(kind="node", name=name, address=node.loopback)
            for name, node in self.nodes.items()
        }
        self.probes = [
            icmp_intent(
                f"reach.{source}.{target}",
                "Original loopback connectivity follows the declared surviving topology.",
                self.loopbacks[source],
                self.loopbacks[target],
            )
            for left, right in sorted(pairs)
            for source, target in ((left, right), (right, left))
        ]
        # An ACL on a transit node may disrupt iBGP even if neither peer is the
        # target. Preserve the original transport paths as well as the anchor.
        if env.bgp_plan and preserve_ibgp_transport:
            for session in env.bgp_plan.sessions:
                if session.session_type == "ibgp":
                    sources[session.remote_device].add(session.local_device)
        self.graph = self._graph(())
        self.paths = _paths_by_destination(self.graph, sources)
        outage_paths = self.paths_without({self.outage.link_id})
        requirement = (
            partial(IsisPathsRequirement, kind="isis_paths", level=2)
            if plan.igp == "isis"
            else partial(OspfPathsRequirement, kind="ospf_paths", area=0)
        )
        self.behavior = tuple(
            requirement(
                id=f"path.{destination}",
                prefix=self.nodes[destination].loopback + "/32",
                paths=self.paths[destination],
                state_paths={"backbone-link-down": outage_paths[destination]},
            )
            for destination in sorted(self.nodes)
            if self.paths[destination]
        )
        self.adjacencies = [
            (link.link_id, tuple(_link_adjacencies(link, plan.igp, self.nodes)))
            for link in self.links
        ]
        self.overlay = tuple(_bgp_intents(env)) if env.bgp_plan else ()
        self.origin_probes = (
            tuple(extra_probe_builder(env.bgp_plan, cases, self.loopbacks))
            if extra_probe_builder is not None
            else ()
        )
        self.healthy = self.contract()

    def _graph(self, removed):
        graph = {node: {} for node in self.nodes}
        for edge in self.links:
            if edge.link_id in removed:
                continue
            a, b = edge.endpoint_a, edge.endpoint_b
            if b in graph[a] and graph[a][b] != edge.metric:
                raise ValueError(
                    "Equal-cost parallel synthesis requires equal original metrics"
                )
            graph[a][b] = graph[b][a] = edge.metric
        return {node: list(peers.items()) for node, peers in graph.items()}

    @cached_property
    def business_paths(self):
        """All business probes in this design share the original IGP graph."""
        origins = defaultdict(set)
        for intent in self.healthy.intents:
            if intent.id.startswith("business."):
                source, destination = endpoint_names(intent)
                origins[destination].add(source)
        by_pair = defaultdict(list)
        for destination, routes in _paths_by_destination(self.graph, origins).items():
            for route in routes:
                by_pair[route[0], destination].append(route)
        return by_pair

    def paths_without(self, removed):
        # Every suffix is itself a shortest path. Deleting links cannot shorten a
        # route, so only recompute pairs that lost *all* their equal-cost paths.
        graph = self._graph(removed)
        edges = {
            (node, peer) for node, neighbors in graph.items() for peer, _ in neighbors
        }
        surviving = {dest: set() for dest in self.paths}
        missing = {dest: set() for dest in self.paths}
        for dest, paths in self.paths.items():
            for path in paths:
                missing[dest].update(path[:-1])
                for i in range(len(path) - 2, -1, -1):
                    if (path[i], path[i + 1]) not in edges:
                        break
                    surviving[dest].add(path[i:])
            missing[dest].difference_update(route[0] for route in surviving[dest])
        replacements = _paths_by_destination(graph, missing)
        return {
            dest: tuple(sorted(routes.union(replacements[dest])))
            for dest, routes in surviving.items()
        }

    def contract(self, removed=()) -> ValidationContract:
        groups = (
            _surviving_components(self.env.plan, removed)
            if removed
            else self.components
        )
        component = {n: index for index, c in enumerate(groups) for n in c}
        intents = [
            i
            for link_id, pair in self.adjacencies
            if link_id not in removed
            for i in pair
        ]
        isolated = {"property": "isolation", "expected": "unreachable"}
        for probe in self.probes:
            source, destination = endpoint_names(probe)
            if component[source] != component[destination]:
                probe = probe.model_copy(update=isolated)
            intents.append(probe)
        overlay = self.overlay
        if removed and self.env.bgp_plan and (site := self.env.bgp_plan.customer_site):
            # Other overlay requirements are independent of the IGP outage.
            if any(
                link.link_id in removed
                and {link.address_a, link.address_b}
                == {site.provider_ip, site.partner_ip}
                for link in self.env.plan.links
            ):
                overlay = tuple(
                    i.model_copy(update=isolated) if i.id.startswith("customer.") else i
                    for i in overlay
                )
        intents.extend(overlay)
        intents.extend(self.origin_probes)
        return ValidationContract(
            contract_id=f"benchmark.{self.scenario}.{self.env.plan.igp}",
            scenario=self.scenario,
            design_source=self.source,
            intents=tuple(sorted(intents, key=lambda i: i.id)),
        )

    def intents_with_paths(self, contract, paths, prefix=None):
        """Stream a whole state or just the route checks for one withdrawal."""
        if prefix is None:
            yield from contract.intents
        addresses = adjacency_addresses(contract.intents)
        for requirement in self.behavior:
            if prefix is None or requirement.prefix == prefix:
                destination = requirement.paths[0][-1]
                yield from link_state_paths_intents(
                    requirement, paths[destination], addresses
                )

    def outage_incident(self) -> ScenarioIncident:
        link = self.outage
        if self.declared_down:
            params = self.declared_down["inject"]
            host, interface = params["host_name"], params["intf_name"]
        else:
            host, interface = link.endpoint_a, link.iface_a
            if self.env.device_profile == "nokia_srlinux":
                interface = srl_e1_name(interface)
            elif self.env.device_profile == "sonic":
                interface = clab_eth_name(interface)
        return ScenarioIncident(
            name="backbone-link-down",
            host_name=host,
            intf_name=interface,
            requirements=self.contract({link.link_id}),
        )


def _withdrawal_commands(
    env, target, prefix, announcement
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Bind the static withdrawal to the installed device syntax and its inverse."""
    device, igp, bgp = env.device_profile, env.plan.igp, env.bgp_plan
    if device == "nokia_srlinux":
        if bgp:
            length = IPv4Network(prefix).prefixlen
            path = f"/routing-policy prefix-set BUSINESS prefix {prefix} mask-length-range {length}..{length}"
            restore = path
        else:
            document = env.routing_documents[target]
            instance = document["srl_nokia-network-instance:network-instance"][0]
            protocol = instance["protocols"][f"srl_nokia-{igp}:{igp}"]["instance"][0]
            path = (
                f"/network-instance default protocols {igp} instance {protocol['name']}"
            )
            if igp == "ospf":
                path += " area " + protocol["area"][0]["area-id"]
            path += " interface system0.0"
            restore = f"{path} passive true"
        commands = ("enter candidate", f"delete {path}", "commit now")
        recovery = ("enter candidate", restore, "commit now")
    elif device == "routeros":
        config = env.deployment_configs[target]
        if bgp:
            # Match the origin list in the deployed configuration.
            origins = "BGP-ORIGINS" if "list=BGP-ORIGINS " in config else "bgp-networks"
            commands = (
                "/ip firewall address-list remove "
                f"[find where list={origins} and address={prefix}]",
            )
            recovery = (
                f"/ip firewall address-list add list={origins} address={prefix}",
            )
        else:
            from nika.platforms.routeros.common import routeros_interface

            loopback = routeros_interface("lo")
            template = next(
                line
                for line in config.splitlines()
                if re.match(rf"/routing[ /]{igp}[ /]interface-template add ", line)
                and re.search(rf" interfaces?={loopback}(?: |$)", line)
            )
            commands = (
                f"/routing {igp} interface-template remove "
                f"[find where interfaces={loopback}]",
            )
            recovery = (template,)
    else:
        # FRR, SONiC and IOS XR share configuration mode. IOS XR needs commit.
        remove, restore = ("no " + announcement,), (announcement,)
        if bgp:
            asn = next(n.asn for n in bgp.nodes if n.device_name == target)
            context = (f"router bgp {asn}", "address-family ipv4 unicast")
        elif device == "iosxr":
            remove = ("no interface Loopback0",)
            if igp == "isis":
                context = (f"router isis {ISIS_PROCESS}",)
                restore = (
                    "interface Loopback0",
                    "passive",
                    "address-family ipv4 unicast",
                )
            else:
                context = ("router ospf CORE", "area 0")
                restore = ("interface Loopback0", "passive enable")
        elif igp == "isis":
            context = ("interface Loopback0" if device == "sonic" else "interface lo",)
            remove = (f"no ip router isis {ISIS_PROCESS}",)
            restore = (f"ip router isis {ISIS_PROCESS}", "isis passive")
        else:
            context = ("router ospf",)
        end = ("commit", "end") if device == "iosxr" else ("end",)
        commands = ("configure terminal", *context, *remove, *end)
        recovery = ("configure terminal", *context, *restore, *end)

    return commands, recovery


def announcement_controls(
    design: IspRoutingDesign, bgp_selections
) -> tuple[RoutingMutation, RoutingRuntimeMutation]:
    """Withdraw one advertised prefix in the analysis and deployment syntaxes."""
    env = design.env
    device = env.device_profile
    igp = env.plan.igp
    new = ""
    if bgp := env.bgp_plan:
        # Keep the transport loopback up so only the business origin is lost.
        origin = bgp.originated[0]
        target, prefix = origin.device, origin.prefix
        network = IPv4Network(prefix)

        def uses_origin(entity):
            return (
                entity is not None
                and entity.address is not None
                and IPv4Network(entity.address, strict=False).subnet_of(network)
            )

        affected = [
            i.id
            for i in design.healthy.intents
            if i.property == "reachability"
            and (
                (
                    i.source is not None
                    and i.source.name != target
                    and uses_origin(i.destination)
                )
                or uses_origin(i.source)
            )
        ]
        affected.extend(
            f"{r.id}.{n.device_name}"
            for r in bgp_selections
            if r.prefix == prefix
            for n in bgp.nodes
            if n.asn == r.asn
        )
        kind, change = "business", "withdraw_origin"
        announcement = f"network {prefix}"
        old = "  " + announcement
    else:
        # The nontrivial component with the first node supplies the test pair.
        anchor, target, *_ = min(c for c in design.components if len(c) > 1)
        prefix = design.nodes[target].loopback + "/32"
        affected = [f"reach.{anchor}.{target}", f"reach.{target}.{anchor}"]
        affected.extend(
            i.id
            for i in design.intents_with_paths(design.healthy, design.paths, prefix)
        )
        kind, change = "loopback", "interface_area"
        announcement = f"network {prefix} area 0.0.0.0"
        old = " " + announcement
        if device == "sonic" and igp == "isis":
            # SONiC keeps the loopback address in CONFIG_DB. Mutate FRR before XR projection.
            new = "interface Loopback0"
            old = f"{new}\n ip router isis {ISIS_PROCESS}\n isis passive"
        elif analysis_device(device, igp) == "iosxr":
            old = (
                " interface Loopback0\n  passive\n  address-family ipv4 unicast\n  !\n !\n"
                if igp == "isis"
                else "  interface Loopback0\n   passive enable\n  !\n"
            )

    commands, recovery = _withdrawal_commands(env, target, prefix, announcement)
    failed = tuple(sorted(affected))
    return (
        RoutingMutation(
            name=f"missing-{kind}-announcement",
            node=target,
            old=old,
            new=new,
            changes=(DesignChange(kind=change, node=target, prefix=prefix),),
            expected_failed_ids=failed,
        ),
        RoutingRuntimeMutation(
            name=f"{kind}-withdrawal",
            node=target,
            commands=commands,
            recovery=recovery,
            expected_failed_ids=failed,
        ),
    )


def rr_controls(env, healthy) -> tuple[RoutingMutation, RoutingRuntimeMutation]:
    """Use the same declared route-reflector client for both controls."""
    role = next(
        i for i in healthy.intents if i.adjacency and i.adjacency.route_reflector_client
    )
    adjacency = role.adjacency
    node, peer = adjacency.local_node, adjacency.remote_address
    device = env.device_profile
    if device != "sonic" and analysis_device(device, env.plan.igp) == "iosxr":
        from nika.platforms.iosxr.common import iosxr_interface

        session = next(
            s
            for s in env.bgp_plan.sessions
            if s.local_device == node and s.remote_ip == peer
        )
        old = f" neighbor {peer}\n  remote-as {session.remote_asn}\n"
        if session.update_source:
            old += f"  update-source {iosxr_interface(session.update_source)}\n"
        new = old + "  address-family ipv4 unicast\n"
        old = new + "   route-reflector-client\n"
    else:
        old, new = f"  neighbor {peer} route-reflector-client", ""

    if device == "nokia_srlinux":
        path = f"/network-instance default protocols bgp neighbor {peer} route-reflector client"
        commands = ("enter candidate", path + " false", "commit now")
        recovery = ("enter candidate", path + " true", "commit now")
    elif device == "routeros":
        command = f"/routing bgp connection set [find where remote.address={peer}] local.role="
        commands, recovery = (command + "ibgp",), (command + "ibgp-rr",)
    else:
        context = ("configure terminal", f"router bgp {adjacency.local_asn}")
        if device == "iosxr":
            context += (f"neighbor {peer}",)
            clause, end = "route-reflector-client", ("commit", "end")
        else:
            clause, end = f"neighbor {peer} route-reflector-client", ("end",)
        context += ("address-family ipv4 unicast",)
        commands = (*context, "no " + clause, *end)
        recovery = (*context, clause, *end)
    return (
        RoutingMutation(
            name="missing-rr-client-role",
            node=node,
            old=old,
            new=new,
            changes=(DesignChange(kind="rr_client", node=node, peer=peer),),
            expected_failed_ids=(role.id,),
        ),
        RoutingRuntimeMutation(
            name="rr-client-role-withdrawal",
            node=node,
            commands=commands,
            recovery=recovery,
            expected_failed_ids=(role.id,),
        ),
    )
