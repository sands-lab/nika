"""Generic routing-validation failure-check primitives and hook registry.

Concrete failures implement ``Failure.routing_validation_handler()`` using these
helpers, while scenario validation builders resolve them via
``resolve_routing_failure_check()`` without importing ``nika.failures``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import cache
from ipaddress import IPv4Address, IPv4Network
from typing import TYPE_CHECKING, Any

from nika.utils.errors import NikaContractError

if TYPE_CHECKING:
    from nika.net_env.contract import (
        NetworkEntity,
        ValidationContract,
        ValidationIntent,
    )
    from nika.net_env.experiment_spec import RoutingFailureCheck

_RESOLVER: Callable[[str], FailureCheckHandler | None] | None = None


def register_routing_failure_check_resolver(
    resolver: Callable[[str], FailureCheckHandler | None],
) -> None:
    """Register the failure-layer callback that returns a failure's check handler."""
    global _RESOLVER
    _RESOLVER = resolver


def resolve_routing_failure_check(failure_id: str) -> FailureCheckHandler | None:
    """Return the failure-owned routing validation handler for ``failure_id``, if any."""
    if _RESOLVER is None:
        raise NikaContractError(
            "Routing failure-check resolver is not registered; import nika.failures "
            "or call register_routing_failure_check_resolver() first."
        )
    return _RESOLVER(failure_id)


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
        [Any, dict[str, Any], FailureCheckContext],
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


def _endpoints(intent: ValidationIntent) -> tuple[NetworkEntity, NetworkEntity]:
    if intent.source is None or intent.destination is None:
        raise ValueError(f"Missing endpoints in intent {intent.id}")
    return intent.source, intent.destination


def _endpoint_names(intent: ValidationIntent) -> tuple[str, str]:
    source, destination = _endpoints(intent)
    return source.name, destination.name


def fault_contract(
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


def already_checked(ctx: FailureCheckContext, failure: str, params: dict) -> bool:
    return any(f.failure == failure and f.params == params for f in ctx.checks)


def next_ibgp_occurrence(
    ctx: FailureCheckContext, failure: str, params: dict
) -> int | None:
    previous = [f for f in ctx.checks if f.failure == failure]
    if any(f.params == params for f in previous):
        return None
    return len(previous) + 1


def ibgp_check_name(failure: str, occurrence: int) -> str:
    return (
        "benchmark-" + failure.replace("_", "-")
        if occurrence == 1
        else f"benchmark-{failure.split('_')[1]}-{occurrence}"
    )


def hijack_origin_probes(
    bgp,
    case: dict[str, Any],
    loopbacks: Mapping[str, NetworkEntity],
    seen: set[tuple[str, str]],
) -> Iterator[ValidationIntent]:
    """Probe return traffic for owned prefixes and isolation for unowned prefixes."""
    from nika.net_env.contract import NetworkEntity, TrafficSelector, ValidationIntent

    params = case["inject"]
    prefix = str(IPv4Network(params["target_network"]))
    observer = params["symptom_host"]
    owner = next((o for o in bgp.originated if o.prefix == prefix), None)
    observers = {observer}
    if owner is None and observer == params["host_name"]:
        observers.add(min(o.device for o in bgp.originated if o.device != observer))
    for node in sorted(observers):
        if (node, prefix) in seen:
            continue
        seen.add((node, prefix))
        suffix = f"{node}.{prefix.replace('/', '-')}"
        if owner is None:
            yield ValidationIntent(
                id=f"isolate.unauthorized.{suffix}",
                description="The original unowned prefix must remain unreachable.",
                property="isolation",
                expected="unreachable",
                source=loopbacks[node],
                destination=NetworkEntity(kind="prefix", name=prefix, address=prefix),
                traffic=TrafficSelector(protocol="icmp", round_trip=True),
            )
        else:
            yield ValidationIntent(
                id=f"origin.{suffix}",
                description="Replies to an owned business prefix must return to its original origin.",
                property="reachability",
                expected="reachable",
                source=NetworkEntity(
                    kind="node", name=owner.device, address=owner.ping_address
                ),
                destination=loopbacks[node],
                traffic=TrafficSelector(protocol="icmp", round_trip=True),
            )


def hijack_impact(design: Any, params: Mapping[str, Any], prefix: str):
    """Determine which observations are stable under metric completion."""
    from nika.net_env.routing.bgp.hijack import best_origin
    from nika.net_env.routing.igp.plan import shortest_distances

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

    observer = f"origin.{params['symptom_host']}.{prefix.replace('/', '-')}"
    diverted = False
    uncertain = set()
    for intent in healthy.intents:
        if intent.property != "reachability":
            continue
        source, destination = _endpoints(intent)
        if not (inside(source) or inside(destination)):
            continue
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


def business_flows(healthy: ValidationContract, target: str) -> set[str]:
    return {
        intent.id
        for intent in healthy.intents
        if intent.id.startswith("business.") and target in _endpoint_names(intent)
    }


def session_impact(design: Any, target: str, *, acl: bool):
    """A router without BGP routes can also disrupt transit traffic."""
    failed, uncertain = set(), set()
    for intent in design.healthy.intents:
        if intent.id.startswith("business."):
            pair = _endpoint_names(intent)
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
            uncertain.add(intent.id)
    return failed, uncertain


def max_prefix_impact(bgp: Any, healthy, selections, params) -> tuple[str, ...]:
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


def requires_ibgp_transport(
    cases: list[dict[str, Any]],
    *,
    resolver: Callable[[str], FailureCheckHandler | None] | None = None,
) -> bool:
    """Return whether any failure in ``cases`` requires preserving iBGP transport paths."""
    lookup = resolve_routing_failure_check if resolver is None else resolver
    return any(
        (handler := lookup(case["failure"])) is not None
        and handler.preserves_ibgp_transport
        for case in cases
    )


def collect_failure_probes(
    bgp,
    cases: list[dict[str, Any]],
    loopbacks: Mapping[str, NetworkEntity],
    *,
    resolver: Callable[[str], FailureCheckHandler | None] | None = None,
) -> Iterator[ValidationIntent]:
    """Collect additional healthy/fault probes declared by registered failure handlers."""
    lookup = resolve_routing_failure_check if resolver is None else resolver
    seen: set[tuple[str, str]] = set()
    for case in cases:
        handler = lookup(case["failure"])
        if handler is None or handler.extra_probes is None:
            continue
        yield from handler.extra_probes(bgp, case, loopbacks, seen)


def build_failure_checks(
    design: Any,
    cases: list[dict[str, Any]],
    selections,
    *,
    resolver: Callable[[str], FailureCheckHandler | None] | None = None,
) -> tuple[tuple, tuple[RoutingFailureCheck, ...]]:
    """Keep one check per declared effect, preserving first occurrence order."""
    lookup = resolve_routing_failure_check if resolver is None else resolver
    ctx = FailureCheckContext(selections=selections)
    for case in cases:
        handler = lookup(case["failure"])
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
