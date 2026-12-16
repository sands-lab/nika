"""Declarative routing failure checks for benchmark ISP validation."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import cache
from ipaddress import IPv4Address, IPv4Network
from typing import Any

from nika.failures.routing_control_plane.bgp.asn_misconfig import ASN_MISCONFIG_OFFSET
from nika.failures.routing_control_plane.bgp.blackhole_community_leak import (
    RTBH_PREFIX_LIST,
)
from nika.failures.support.ospf_config import ospf_networks
from nika.net_env.contract import NetworkEntity, ValidationContract, ValidationIntent
from nika.net_env.isp.bgp.hijack import best_origin
from nika.net_env.isp.bgp.plan import BgpPlan
from nika.net_env.isp.igp.frr import render_frr_conf
from nika.net_env.isp.igp.plan import shortest_distances
from nika.net_env.synthesis.changes import DesignChange
from nika.net_env.utils.kathara.frr_origin import BGP_ORIGIN_IFACE
from nika.workflows.validation.isp_design import (
    IspRoutingDesign,
    endpoint_names,
    endpoints,
    icmp_intent,
)
from nika.workflows.validation.scenario_spec import RoutingFailureCheck


@dataclass
class FailureCheckContext:
    """Per-experiment state accumulated while compiling routing failure checks."""

    selections: Any
    checks: list[RoutingFailureCheck] = field(default_factory=list)
    states: dict[str, dict[str, tuple[tuple[str, ...], ...]]] = field(
        default_factory=dict
    )
    max_prefix_sessions: dict[str, set[tuple[str, str]]] = field(
        default_factory=lambda: defaultdict(set)
    )


@dataclass(frozen=True)
class FailureCheckHandler:
    """Declarative strategy for one routing failure's validation checks."""

    build: Callable[
        [IspRoutingDesign, dict[str, Any], FailureCheckContext],
        RoutingFailureCheck | None,
    ]
    bgp_modes: frozenset[str] | None = None
    preserves_ibgp_transport: bool = False
    extra_probes: (
        Callable[
            [Any, dict[str, Any], Mapping[str, NetworkEntity], set[tuple[str, str]]],
            Iterator[ValidationIntent],
        ]
        | None
    ) = None


def _fault_contract(
    healthy: ValidationContract, failed, uncertain, *, invert: bool = False
) -> ValidationContract:
    """Keep unaffected checks. Invert probes only when the incident fixes their outcome."""
    intents = []
    for intent in healthy.intents:
        if intent.id in uncertain:
            continue
        if intent.id not in failed:
            intents.append(intent)
        elif invert:
            if intent.bgp_route:
                # The previously dormant unauthorized origin is now visible.
                changes = {
                    "expected": "selected",
                    "bgp_route": intent.bgp_route.model_copy(update={"present": True}),
                }
            elif intent.property == "isolation":
                changes = {"property": "reachability", "expected": "reachable"}
            else:
                changes = {"property": "isolation", "expected": "unreachable"}
            intents.append(intent.model_copy(update=changes))
    return healthy.model_copy(update={"intents": tuple(intents)})


def _already_checked(ctx: FailureCheckContext, failure: str, params: dict) -> bool:
    return any(f.failure == failure and f.params == params for f in ctx.checks)


def _next_ibgp_occurrence(
    ctx: FailureCheckContext, failure: str, params: dict
) -> int | None:
    previous = [f for f in ctx.checks if f.failure == failure]
    if any(f.params == params for f in previous):
        return None
    return len(previous) + 1


def _ibgp_check_name(failure: str, occurrence: int) -> str:
    return (
        "benchmark-" + failure.replace("_", "-")
        if occurrence == 1
        else f"benchmark-{failure.split('_')[1]}-{occurrence}"
    )


def _hijack_origin_probes(
    bgp,
    case: dict[str, Any],
    loopbacks: Mapping[str, NetworkEntity],
    seen: set[tuple[str, str]],
) -> Iterator[ValidationIntent]:
    """Probe return traffic for owned prefixes and isolation for unowned prefixes."""
    params = case["inject"]
    prefix = str(IPv4Network(params["target_network"]))
    observer = params["symptom_host"]
    owner = next((o for o in bgp.originated if o.prefix == prefix), None)
    observers = {observer}
    if owner is None and observer == params["host_name"]:
        # A local connected route alone cannot demonstrate propagation.
        observers.add(min(o.device for o in bgp.originated if o.device != observer))
    for node in sorted(observers):
        if (node, prefix) in seen:
            continue
        seen.add((node, prefix))
        suffix = f"{node}.{prefix.replace('/', '-')}"
        if owner is None:
            yield icmp_intent(
                f"isolate.unauthorized.{suffix}",
                "The original unowned prefix must remain unreachable.",
                loopbacks[node],
                NetworkEntity(kind="prefix", name=prefix, address=prefix),
                reachable=False,
            )
        else:
            yield icmp_intent(
                f"origin.{suffix}",
                "Replies to an owned business prefix must return to its original origin.",
                NetworkEntity(
                    kind="node", name=owner.device, address=owner.ping_address
                ),
                loopbacks[node],
            )


def _hijack_impact(design: IspRoutingDesign, params, prefix):
    """Determine which observations are stable under metric completion."""
    healthy, graph, bgp = design.healthy, design.graph, design.env.bgp_plan
    target = params["host_name"]
    owner = next((o.device for o in bgp.originated if o.prefix == prefix), None)
    if owner is None:
        return {
            i.id
            for i in healthy.intents
            if i.id.startswith("isolate.unauthorized.")
            and i.destination is not None
            and i.destination.address == prefix
        }, set()

    # Each router forwards on its own best origin (original IGP
    # cost, then router ID), so a packet into the prefix reaches
    # the owner only if no router on its way selects the hijacker.
    cost = {node: shortest_distances(graph, node) for node in graph}
    asn = {n.device_name: n.asn for n in bgp.nodes}
    router_id = {n.device_name: n.router_id for n in bgp.nodes}
    reflectors = [
        n.device_name for n in bgp.nodes if "rr" in n.roles and n.asn == asn[owner]
    ]

    def delivered(node, seen=()):
        if node in (owner, target):
            return {node}
        if node in seen:
            return {None}
        origin = best_origin(node, [owner, target], reflectors, cost, router_id)
        # The IGP graph is symmetric. Reuse its distances rather than
        # enumerating entire ECMP paths to extract just the first hops.
        result = set()
        for hop, metric in graph[node]:
            if origin in cost[hop] and metric + cost[hop][origin] == cost[node][origin]:
                result.update(delivered(hop, (*seen, node)))
        return result

    @cache
    def endpoint(node):
        ends = delivered(node)
        if len(ends) != 1:
            raise ValueError(
                "Hijack diversion with mixed ECMP outcomes requires flow-hash semantics"
            )
        return ends.pop()

    network = IPv4Network(prefix)

    def inside(entity):
        return (
            bool(entity.address)
            and IPv4Address(entity.address.split("/")[0]) in network
        )

    # Replies must reach the owner, whereas requests can reach either origin.
    observer = f"origin.{params['symptom_host']}.{prefix.replace('/', '-')}"
    diverted = False
    uncertain = set()
    for intent in healthy.intents:
        if intent.property != "reachability":
            continue
        source, destination = endpoints(intent)
        if not (inside(source) or inside(destination)):
            continue
        # Check every affected endpoint for ambiguous ECMP, even when its
        # outcome depends on the completed owner/hijacker cost ordering.
        lost = (inside(source) and endpoint(destination.name) != owner) or (
            inside(destination) and endpoint(source.name) is None
        )
        if intent.id == observer:
            diverted = lost
        else:
            uncertain.add(intent.id)
    if not diverted:
        raise ValueError("Benchmark hijack of an owned prefix must divert its observer")
    return {observer}, uncertain


def _business_flows(healthy: ValidationContract, target: str) -> set[str]:
    return {
        intent.id
        for intent in healthy.intents
        if intent.id.startswith("business.") and target in endpoint_names(intent)
    }


def _session_impact(design: IspRoutingDesign, target, *, acl):
    """A router without BGP routes can also disrupt transit traffic."""
    failed, uncertain = set(), set()
    for intent in design.healthy.intents:
        if intent.id.startswith("business."):
            pair = endpoint_names(intent)
            if target in pair:
                failed.add(intent.id)
                continue
            hits = [target in path for path in design.business_paths[pair]]
            if not hits:
                continue
        elif (adj := intent.adjacency) and adj.protocol == "bgp":
            if not acl:
                if target in (adj.local_node, adj.remote_node):
                    failed.add(intent.id)
                continue
            hits = [
                target in path
                for path in design.paths[adj.remote_node]
                if path[0] == adj.local_node
            ]
            if not hits:
                raise ValueError("BGP ACL requires declared session transport paths")
        else:
            continue
        if all(hits):
            failed.add(intent.id)
        elif any(hits):
            # Only some ECMP paths cross the failed router.
            uncertain.add(intent.id)
    return failed, uncertain


def _max_prefix_impact(
    bgp: BgpPlan | None, healthy, selections, params
) -> tuple[str, ...]:
    receiver, peer = params["receiver_name"], params["peer_name"]
    endpoint = receiver, peer, params["neighbor_ip"]
    session = (
        next(
            (
                s
                for s in bgp.sessions
                if (s.local_device, s.remote_device, s.remote_ip) == endpoint
            ),
            None,
        )
        if bgp
        else None
    )
    if bgp is None or session is None:
        raise ValueError(
            f"Unknown max-prefix session: {receiver} to {peer} at {endpoint[2]}"
        )
    failed = {
        i.id
        for i in healthy.intents
        if (adj := i.adjacency)
        and adj.protocol == "bgp"
        and endpoint
        in (
            (adj.local_node, adj.remote_node, adj.remote_address),
            (adj.remote_node, adj.local_node, adj.local_address),
        )
    }
    # Losing the last session between two ASes makes their original
    # direct exit choices impossible, even when transit preserves service.
    alternatives = any(
        s.session_type == "ebgp"
        and (s.local_asn, s.remote_asn) == (session.local_asn, session.remote_asn)
        and (s.local_device, s.remote_device, s.local_ip, s.remote_ip)
        != (receiver, peer, session.local_ip, session.remote_ip)
        for s in bgp.sessions
    )
    if session.session_type == "ebgp" and not alternatives:
        directions = {
            (session.local_asn, session.remote_asn),
            (session.remote_asn, session.local_asn),
        }
        failed.update(
            f"{r.id}.{n.device_name}"
            for r in selections
            if (r.asn, r.candidates[0]) in directions
            for n in bgp.nodes
            if n.asn == r.asn
        )
    site = bgp.customer_site
    if site and {receiver, peer} == {site.provider, site.partner}:
        (service,) = [
            o for o in bgp.originated if o.ping_address == site.service_address
        ]
        failed.add(f"customer.{service.device}.{site.provider}")
    return tuple(sorted(failed))


def _ospf_area_misconfig_check(
    design: IspRoutingDesign, case: dict[str, Any], ctx: FailureCheckContext
) -> RoutingFailureCheck | None:
    """Compare healthy and partitioned next hops, then bind the area change."""
    target = case["inject"]["host_name"]
    name = "benchmark-area-" + target
    if name in ctx.states:
        return None
    env = design.env
    removed = {
        link.link_id
        for link in design.links
        if target in (link.endpoint_a, link.endpoint_b)
    }
    affected_paths = design.paths_without(removed)
    affected_contract = design.contract(removed)
    affected = design.intents_with_paths(affected_contract, affected_paths)
    by_id = {i.id: i for i in affected}
    failed = sorted(
        i.id
        for i in design.intents_with_paths(design.healthy, design.paths)
        if i.id not in by_id
        or by_id[i.id].property == "isolation"
        or i.route_next_hops != by_id[i.id].route_next_hops
    )
    if env.device_profile == "sonic":
        config = env.sonic_routers[target].frr_conf
    elif env.device_profile == "nokia_srlinux":
        node = design.nodes[target]
        config = render_frr_conf(node, igp=env.plan.igp, interfaces=node.interfaces)
    else:
        config = design.nodes[target].frr_conf
    old = (
        "router ospf\n" + config.split("router ospf\n", 1)[1].split("\n!", 1)[0] + "\n"
    )
    statements = ospf_networks(old)
    correct_area = statements[0][1]
    wrong_area = "66" if correct_area != "66" else "99"
    new = old
    changes = []
    for prefix, area in statements:
        if area != correct_area:
            continue
        new = new.replace(
            f"network {prefix} area {area}\n",
            f"network {prefix} area {wrong_area}\n",
        )
        changes.append(
            DesignChange(
                kind="interface_area",
                node=target,
                prefix=str(IPv4Network(prefix, strict=False)),
                area=wrong_area,
            )
        )
    ctx.states[name] = affected_paths
    return RoutingFailureCheck(
        name=name,
        failure=case["failure"],
        params=case["inject"],
        restore_nodes=(target,),
        requirements=affected_contract,
        expected_failed_ids=tuple(failed),
        static_edits={target: (old, new)},
        changes=tuple(changes),
    )


def _bgp_max_prefix_check(
    design: IspRoutingDesign, case: dict[str, Any], ctx: FailureCheckContext
) -> RoutingFailureCheck | None:
    params = case["inject"]
    receiver = params["receiver_name"]
    session = params["peer_name"], params["neighbor_ip"]
    peers = ctx.max_prefix_sessions[receiver]
    if session in peers:
        return None
    peers.add(session)
    # Keep the first ID stable, even for names ending in a number.
    suffix = "" if len(peers) == 1 else str(len(peers))
    return RoutingFailureCheck(
        name=f"benchmark-max-prefix{suffix}-{receiver}",
        failure=case["failure"],
        params=params,
        restore_nodes=(receiver, params["peer_name"]),
        expected_failed_ids=_max_prefix_impact(
            design.env.bgp_plan, design.healthy, ctx.selections, params
        ),
    )


def _bgp_rpki_leak_check(
    design: IspRoutingDesign, case: dict[str, Any], ctx: FailureCheckContext
) -> RoutingFailureCheck | None:
    failure, params = case["failure"], case["inject"]
    if _already_checked(ctx, failure, params):
        return None
    info, healthy = design.env.bgp_plan.inventory, design.healthy
    failed = tuple(
        i.id for i in healthy.intents if i.id.startswith("rpki.non_rov_observer.")
    )
    edits = {
        node: ("route-map BGP-OUT deny 5", "route-map BGP-OUT permit 5")
        for node in info["leaker_as_devices"]
    }
    return RoutingFailureCheck(
        name="benchmark-rpki-leak",
        failure=failure,
        params=params,
        restore_nodes=tuple(info["leaker_as_devices"]),
        expected_failed_ids=failed,
        unconstrained_ids=(),
        requirements=_fault_contract(healthy, failed, (), invert=True),
        static_edits=edits,
    )


def _bgp_rtbh_leak_check(
    design: IspRoutingDesign, case: dict[str, Any], ctx: FailureCheckContext
) -> RoutingFailureCheck | None:
    failure, params = case["failure"], case["inject"]
    if _already_checked(ctx, failure, params):
        return None
    info, healthy = design.env.bgp_plan.inventory, design.healthy
    route_map, prefix, community = (
        info["leaker_outbound_route_map"],
        info["target_prefix"],
        info["blackhole_community"],
    )
    old = f"route-map {route_map} permit 10"
    new = (
        f"ip prefix-list {RTBH_PREFIX_LIST} seq 5 permit {prefix} le 24\n"
        f"route-map {route_map} permit 5\n"
        f" match ip address prefix-list {RTBH_PREFIX_LIST}\n"
        f" set community {community} additive\n!\n" + old
    )
    failed = tuple(i.id for i in healthy.intents if i.id.startswith("rtbh.provider."))
    # Flows into the blackholed prefix fail only on paths through
    # the provider that discards it.
    unconstrained = tuple(
        i.id
        for i in healthy.intents
        if i.id.startswith("business.")
        and any(
            entity is not None
            and entity.address is not None
            and IPv4Network(entity.address).subnet_of(IPv4Network(prefix))
            for entity in (i.source, i.destination)
        )
    )
    return RoutingFailureCheck(
        name="benchmark-rtbh-community",
        failure=failure,
        params=params,
        restore_nodes=(info["leaker_device"],),
        expected_failed_ids=failed,
        unconstrained_ids=unconstrained,
        requirements=_fault_contract(healthy, failed, unconstrained, invert=True),
        static_edits={info["leaker_device"]: (old, new)},
    )


def _bgp_asn_misconfig_check(
    design: IspRoutingDesign, case: dict[str, Any], ctx: FailureCheckContext
) -> RoutingFailureCheck | None:
    failure, params = case["failure"], case["inject"]
    occurrence = _next_ibgp_occurrence(ctx, failure, params)
    if occurrence is None:
        return None
    target = params["host_name"]
    asn = next(n.asn for n in design.env.bgp_plan.nodes if n.device_name == target)
    # FRR and IOS XR, the analyzed syntaxes, share this header.
    old = f"router bgp {asn}\n"
    new = f"router bgp {asn + ASN_MISCONFIG_OFFSET}\n"
    failed, uncertain = _session_impact(design, target, acl=False)
    return RoutingFailureCheck(
        name=_ibgp_check_name(failure, occurrence),
        failure=failure,
        params=params,
        restore_nodes=(target,),
        requirements=_fault_contract(design.healthy, failed, uncertain),
        expected_failed_ids=tuple(sorted(failed)),
        unconstrained_ids=tuple(sorted(uncertain)),
        static_edits={target: (old, new)},
        changes=(
            DesignChange(kind="local_asn", node=target, asn=asn + ASN_MISCONFIG_OFFSET),
        ),
    )


def _bgp_acl_block_check(
    design: IspRoutingDesign, case: dict[str, Any], ctx: FailureCheckContext
) -> RoutingFailureCheck | None:
    failure, params = case["failure"], case["inject"]
    occurrence = _next_ibgp_occurrence(ctx, failure, params)
    if occurrence is None:
        return None
    target = params["host_name"]
    acl = design.env.device_profile != "nokia_srlinux"
    failed, uncertain = _session_impact(design, target, acl=acl)
    return RoutingFailureCheck(
        name=_ibgp_check_name(failure, occurrence),
        failure=failure,
        params=params,
        restore_nodes=(target,),
        requirements=_fault_contract(design.healthy, failed, uncertain),
        expected_failed_ids=tuple(sorted(failed)),
        unconstrained_ids=tuple(sorted(uncertain)),
        restore_nft_nodes=(target,) if acl else (),
    )


def _bgp_missing_route_check(
    design: IspRoutingDesign, case: dict[str, Any], ctx: FailureCheckContext
) -> RoutingFailureCheck | None:
    failure, params = case["failure"], case["inject"]
    occurrence = _next_ibgp_occurrence(ctx, failure, params)
    if occurrence is None:
        return None
    target = params["host_name"]
    if not any(
        o.device == target and o.prefix == params["prefix"]
        for o in design.env.bgp_plan.originated
    ):
        raise ValueError("Benchmark withdrawal must name an original owned prefix")
    failed = _business_flows(design.healthy, target)
    return RoutingFailureCheck(
        name=_ibgp_check_name(failure, occurrence),
        failure=failure,
        params=params,
        restore_nodes=(target,),
        requirements=_fault_contract(design.healthy, failed, set()),
        expected_failed_ids=tuple(sorted(failed)),
        unconstrained_ids=(),
    )


def _bgp_hijacking_check(
    design: IspRoutingDesign, case: dict[str, Any], ctx: FailureCheckContext
) -> RoutingFailureCheck | None:
    failure, params = case["failure"], case["inject"]
    occurrence = _next_ibgp_occurrence(ctx, failure, params)
    if occurrence is None:
        return None
    target = params["host_name"]
    prefix = str(IPv4Network(params["target_network"]))
    failed, uncertain = _hijack_impact(design, params, prefix)
    return RoutingFailureCheck(
        name=_ibgp_check_name(failure, occurrence),
        failure=failure,
        params=params,
        restore_nodes=(target,),
        requirements=_fault_contract(design.healthy, failed, uncertain, invert=True),
        expected_failed_ids=tuple(sorted(failed)),
        unconstrained_ids=tuple(sorted(uncertain)),
        recovery_commands={
            target: (
                f"vtysh -c 'configure terminal' -c 'interface {BGP_ORIGIN_IFACE}' -c 'no ip address {prefix}' -c 'end'",
                f"ip route del local {prefix} dev {BGP_ORIGIN_IFACE} table local 2>/dev/null || true",
                f"ip addr del {prefix} dev {BGP_ORIGIN_IFACE} 2>/dev/null || true",
            )
        },
    )


_IBGP_RR_ONLY = frozenset({"ibgp_rr"})

_ROUTING_FAILURE_CHECKS: dict[str, FailureCheckHandler] = {
    "ospf_area_misconfiguration": FailureCheckHandler(build=_ospf_area_misconfig_check),
    "bgp_max_prefix_exceeded": FailureCheckHandler(build=_bgp_max_prefix_check),
    "bgp_rpki_invalid_route_leak": FailureCheckHandler(build=_bgp_rpki_leak_check),
    "bgp_blackhole_community_leak": FailureCheckHandler(build=_bgp_rtbh_leak_check),
    "bgp_asn_misconfig": FailureCheckHandler(
        build=_bgp_asn_misconfig_check,
        bgp_modes=_IBGP_RR_ONLY,
    ),
    "bgp_acl_block": FailureCheckHandler(
        build=_bgp_acl_block_check,
        bgp_modes=_IBGP_RR_ONLY,
        preserves_ibgp_transport=True,
    ),
    "bgp_missing_route_advertisement": FailureCheckHandler(
        build=_bgp_missing_route_check,
        bgp_modes=_IBGP_RR_ONLY,
    ),
    "bgp_hijacking": FailureCheckHandler(
        build=_bgp_hijacking_check,
        bgp_modes=_IBGP_RR_ONLY,
        extra_probes=_hijack_origin_probes,
    ),
}


def requires_ibgp_transport(cases: list[dict[str, Any]]) -> bool:
    """Return whether any failure in ``cases`` requires preserving iBGP transport paths."""
    return any(
        (handler := _ROUTING_FAILURE_CHECKS.get(case["failure"])) is not None
        and handler.preserves_ibgp_transport
        for case in cases
    )


def collect_failure_probes(
    bgp, cases: list[dict[str, Any]], loopbacks: Mapping[str, NetworkEntity]
) -> Iterator[ValidationIntent]:
    """Collect additional healthy/fault probes declared by registered failure handlers."""
    seen: set[tuple[str, str]] = set()
    for case in cases:
        handler = _ROUTING_FAILURE_CHECKS.get(case["failure"])
        if handler is None or handler.extra_probes is None:
            continue
        yield from handler.extra_probes(bgp, case, loopbacks, seen)


def build_failure_checks(
    design: IspRoutingDesign, cases: list[dict[str, Any]], selections
) -> tuple[tuple, tuple[RoutingFailureCheck, ...]]:
    """Keep one check per declared effect, preserving first occurrence order."""
    ctx = FailureCheckContext(selections=selections)
    for case in cases:
        handler = _ROUTING_FAILURE_CHECKS.get(case["failure"])
        if handler is None:
            continue
        if (
            handler.bgp_modes is not None
            and design.env.bgp_mode not in handler.bgp_modes
        ):
            continue
        check = handler.build(design, case, ctx)
        if check is not None:
            ctx.checks.append(check)
    if not ctx.states:
        return design.behavior, tuple(ctx.checks)
    behavior = []
    for requirement in design.behavior:
        destination = requirement.paths[0][-1]
        additional = {name: paths[destination] for name, paths in ctx.states.items()}
        behavior.append(
            requirement.model_copy(
                update={"state_paths": requirement.state_paths | additional}
            )
        )
    return tuple(behavior), tuple(ctx.checks)
