"""Lower declared routing sketches to NetComplete and bind solved parameters."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, model_validator

from nika.net_env.contract import (
    AdjacencyExpectation,
    ContractModel,
    ValidationContract,
)
from nika.net_env.routing.bgp.plan import BgpPlan
from nika.net_env.routing.bgp.policy import BgpPolicyTerm
from nika.net_env.routing.igp.plan import RoutingPlan
from nika.net_env.synthesis.parameters import (
    BgpExport,
    BgpImport,
    ImportPreference,
    IsisMetric,
    OspfCost,
    RoutingParameters,
)
from nika.net_env.synthesis.requirements import (
    BgpAsSelectionRequirement,
    BgpImportPeer,
    BgpSelectionRequirement,
    IsisPathsRequirement,
    OspfPathRequirement,
    OspfPathsRequirement,
    RoutingRequirement,
)
from nika.net_env.synthesis.runner import run_netcomplete


class BgpFabricCompletion(ContractModel):
    kind: Literal["bgp_fabric"]
    # Prefix ownership and all-router shortest-AS-path propagation are original inputs.
    origins: dict[str, str] = Field(min_length=1)

    @model_validator(mode="after")
    def valid_prefixes(self):
        for prefix in self.origins:
            IPv4Network(prefix)
        return self


class OspfAreaCompletion(ContractModel):
    kind: Literal["ospf_area"]
    area: int = Field(ge=0, le=4294967295)
    routers: tuple[str, ...] = Field(min_length=2)
    requirements: tuple[str, ...] = Field(min_length=1)
    parallel_links: Literal["reject", "equal_cost"] = "reject"

    @model_validator(mode="after")
    def valid_scope(self):
        if len(set(self.routers)) != len(self.routers):
            raise ValueError("OSPF routers must be distinct")
        return self


class IsisLevelCompletion(ContractModel):
    """Reuse positive-weight shortest-path synthesis for one IS-IS L2 domain."""

    kind: Literal["isis_level"]
    level: Literal[2] = 2
    routers: tuple[str, ...] = Field(min_length=2)
    requirements: tuple[str, ...] = Field(min_length=1)
    parallel_links: Literal["reject", "equal_cost"] = "reject"

    @model_validator(mode="after")
    def distinct_routers(self):
        if len(set(self.routers)) != len(self.routers):
            raise ValueError("IS-IS routers must be distinct")
        return self


class BgpImportCompletion(ContractModel):
    kind: Literal["bgp_imports"]
    requirements: tuple[str, ...] = Field(min_length=1)


class BgpAsImportCompletion(ContractModel):
    kind: Literal["bgp_as_imports"]
    requirements: tuple[str, ...] = Field(min_length=1)


RoutingCompletion = Annotated[
    BgpFabricCompletion
    | OspfAreaCompletion
    | IsisLevelCompletion
    | BgpImportCompletion
    | BgpAsImportCompletion,
    Field(discriminator="kind"),
]


def complete_routing(spec, env, directory: Path, *, image: str) -> RoutingParameters:
    completion = spec.completion
    if isinstance(completion, tuple):
        if not completion:
            raise ValueError("A composed completion must contain at least one stage")
        solved = [
            complete_routing(
                spec.model_copy(update={"completion": stage}),
                env,
                directory / f"stage-{index}",
                image=image,
            )
            for index, stage in enumerate(completion)
        ]
        return RoutingParameters(
            **{
                name: tuple(item for result in solved for item in getattr(result, name))
                for name in RoutingParameters.model_fields
            }
        )

    if isinstance(completion, BgpAsImportCompletion):
        selected = _select(
            spec.behavior,
            completion.requirements,
            BgpAsSelectionRequirement,
            "AS import completion requires distinct original AS selections",
        )
        return _as_imports(
            selected, env.bgp_plan, directory, image, spec.solver_timeout_sec
        )
    adjacencies = [i.adjacency for i in spec.healthy.intents if i.adjacency]
    if isinstance(completion, BgpFabricCompletion):
        return _fabric(
            completion, adjacencies, env, directory, image, spec.solver_timeout_sec
        )
    if isinstance(completion, (OspfAreaCompletion, IsisLevelCompletion)):
        return _link_state(completion, spec, env, adjacencies, directory, image)
    if isinstance(completion, BgpImportCompletion):
        imports = _select(
            spec.behavior,
            completion.requirements,
            BgpSelectionRequirement,
            "BGP completion must reference distinct original selection requirements",
        )
        return _complete_imports(
            imports, env.bgp_import_peers(), directory, image, spec.solver_timeout_sec
        )
    raise ValueError("No supported routing completion was declared")


def _select[T](
    behavior: tuple[RoutingRequirement, ...],
    names: tuple[str, ...],
    kind: type[T] | tuple[type[T], ...],
    error: str,
) -> list[T]:
    by_id = {r.id: r for r in behavior}
    selected: list[T] = []
    if len(set(names)) != len(names):
        raise ValueError(error)
    for name in names:
        item = by_id.get(name)
        if not isinstance(item, kind):
            raise ValueError(error)
        selected.append(item)
    return selected


def _as_imports(
    selected: list[BgpAsSelectionRequirement],
    plan: BgpPlan | None,
    directory: Path,
    image: str,
    timeout: float,
) -> RoutingParameters:
    if plan is None:
        raise ValueError("AS import completion requires a fixed BGP sketch")
    sessions = [s for s in plan.sessions if s.session_type == "ebgp"]
    addresses = {(s.local_asn, s.remote_asn): s.remote_ip for s in sessions}
    peers = [
        BgpImportPeer(
            node=f"as{local}",
            interface=f"as{remote}",
            local_asn=local,
            remote_asn=remote,
            remote_address=addresses[local, remote],
        )
        for local, remote in sorted(addresses)
    ]
    requirements = [
        BgpSelectionRequirement(
            kind="bgp_selection",
            id=r.id,
            node=f"as{r.asn}",
            prefix=r.prefix,
            candidates=tuple(f"as{c}" for c in r.candidates),
        )
        for r in selected
    ]
    logical = _complete_imports(requirements, peers, directory, image, timeout)
    grouped = defaultdict(list)
    for p in logical.import_preferences:
        if p.prefix is None:
            raise ValueError("AS imports require a prefix-specific policy")
        grouped[p.node, p.interface].append(
            BgpPolicyTerm(
                prefix=p.prefix,
                permit=p.permit,
                local_preference=p.local_preference,
            )
        )
    return RoutingParameters(
        bgp_imports=tuple(
            BgpImport(node=s.local_device, neighbor=s.remote_ip, terms=tuple(terms))
            for s in sorted(sessions, key=lambda s: (s.local_device, s.remote_ip))
            if (terms := grouped.get((f"as{s.local_asn}", f"as{s.remote_asn}")))
        )
    )


def _fabric(
    completion: BgpFabricCompletion,
    adjacencies: list[AdjacencyExpectation],
    env,
    directory: Path,
    image: str,
    timeout: float,
) -> RoutingParameters:
    adjacencies = [a for a in adjacencies if a.protocol == "bgp"]
    routers = {}
    for adjacency in adjacencies:
        if (
            adjacency.local_node in routers
            and routers[adjacency.local_node] != adjacency.local_asn
        ):
            raise ValueError("Conflicting declared BGP ASNs")
        routers[adjacency.local_node] = adjacency.local_asn
    if not routers or not set(completion.origins.values()) <= set(routers):
        raise ValueError("BGP origins require declared device adjacencies")
    if len(set(routers.values())) != len(routers):
        raise ValueError("Device BGP completion requires distinct router ASNs")
    configured_origins = env.bgp_origin_prefixes()
    if configured_origins != completion.origins:
        raise ValueError(
            "Declared BGP origins must cover the candidate's origin sketch"
        )
    pairs = {(a.local_node, a.remote_node) for a in adjacencies}
    if any((b, a) not in pairs for a, b in pairs):
        raise ValueError("Device-level synthesis requires both adjacency directions")
    result = _solve_exports(
        completion.origins, routers, pairs, directory, image, timeout
    )
    terms = defaultdict(list)
    addresses = {(a.local_node, a.remote_node): a.remote_address for a in adjacencies}
    for row in result:
        terms[row["node"], addresses[row["node"], row["peer"]]].append(
            BgpPolicyTerm(prefix=row["prefix"], permit=row["permit"])
        )
    return RoutingParameters(
        bgp_exports=tuple(
            BgpExport(
                node=node,
                neighbor=neighbor,
                terms=tuple(sorted(values, key=lambda t: t.prefix)),
            )
            for (node, neighbor), values in sorted(terms.items())
        )
    )


def _solve_exports(
    origins: dict[str, str],
    routers: dict[str, int | None],
    pairs: set[tuple[str, str]],
    directory: Path,
    image: str,
    timeout: float,
) -> list[dict]:
    # Each prefix is solved independently for all shortest AS paths.
    # With distinct ASNs, exchanging origins with identical neighbors
    # preserves every path constraint. Solve one prefix per such class.
    neighbors = defaultdict(set)
    for node, peer in pairs:
        neighbors[node].add(peer)
    representatives = {}
    copies = defaultdict(list)
    for prefix, origin in sorted(origins.items()):
        representative = representatives.setdefault(
            frozenset(neighbors[origin]), prefix
        )
        if prefix != representative:
            other = origins[representative]
            copies[representative].append((prefix, {origin: other, other: origin}))
    payload = {
        "kind": "bgp_graph",
        "routers": routers,
        "links": sorted({tuple(sorted(pair)) for pair in pairs}),
        "traffic": [
            dict(prefix=p, origin=origins[p]) for p in representatives.values()
        ],
    }
    solved = run_netcomplete(payload, directory, image=image, timeout=timeout)
    result = list(solved)
    for row in solved:
        node, peer = row["node"], row["peer"]
        for prefix, swap in copies[row["prefix"]]:
            result.append(
                dict(
                    row,
                    prefix=prefix,
                    node=swap.get(node, node),
                    peer=swap.get(peer, peer),
                )
            )
    expected = {(a, b, p) for a, b in pairs for p in origins}
    actual = [(r["node"], r["peer"], r["prefix"]) for r in result]
    if len(actual) != len(expected) or set(actual) != expected:
        raise ValueError("Incomplete device-level BGP solution")
    return result


_LinkState = OspfAreaCompletion | IsisLevelCompletion
_Path = IsisPathsRequirement | OspfPathRequirement | OspfPathsRequirement
_Physical = tuple[str, str, str, str]


def _link_requirements(
    completion: _LinkState, spec
) -> tuple[list[_Path], dict[str, ValidationContract]]:
    kind: tuple[type[_Path], ...] = (
        (IsisPathsRequirement,)
        if isinstance(completion, IsisLevelCompletion)
        else (OspfPathRequirement, OspfPathsRequirement)
    )
    selected = _select(
        spec.behavior,
        completion.requirements,
        kind,
        "Link-state completion must reference distinct original path requirements",
    )
    routers = set(completion.routers)
    for requirement in selected:
        if isinstance(completion, OspfAreaCompletion) and (
            isinstance(requirement, IsisPathsRequirement)
            or requirement.area != completion.area
        ):
            raise ValueError("Link-state paths must stay within the declared area")
        base = (
            (requirement.path,)
            if isinstance(requirement, OspfPathRequirement)
            else requirement.paths
        )
        paths = (
            base,
            *(requirement.paths_in(state) for state in requirement.state_paths),
        )
        if any(not routers.issuperset(path) for group in paths for path in group):
            raise ValueError("Link-state paths must stay within the declared area")
    states = {"healthy": spec.healthy}
    state_names = {state for r in selected for state in r.state_paths}
    states.update(
        {
            i.name: i.requirements
            for i in (*spec.incidents, *spec.failure_checks)
            if i.name in state_names and i.requirements
        }
    )
    if not state_names <= states.keys():
        raise ValueError("Link-state completion references an undeclared incident")
    return selected, states


def _local_interface(env, a: AdjacencyExpectation, completion: _LinkState) -> str:
    """Bind an adjacency to a concrete design interface before rendering."""
    design = getattr(env, "routing_design", None)
    plan = getattr(env, "plan", None)
    if design is not None:
        if isinstance(completion, IsisLevelCompletion):
            raise ValueError("Recorded routing designs declare OSPF only")
        router = design.routers[a.local_node]
        found = [
            i
            for i in router.interfaces
            if str(IPv4Interface(i.address).ip) == a.local_address
        ]
        if len(found) != 1:
            raise ValueError(
                "Link-state address does not identify one concrete interface"
            )
        if router.ospf_area(found[0]) != str(IPv4Address(completion.area)):
            raise ValueError(
                "Link-state completion requires links wholly within the declared area"
            )
        return found[0].name
    if isinstance(plan, RoutingPlan):
        if plan.igp != a.protocol or (
            isinstance(completion, OspfAreaCompletion) and completion.area != 0
        ):
            raise ValueError("Link-state area differs from completion sketch")
        (node,) = [n for n in plan.nodes if n.device_name == a.local_node]
        found = [i for i in node.interfaces if i.address == a.local_address]
        if len(found) != 1:
            raise ValueError(
                "Link-state address does not identify one concrete interface"
            )
        if found[0].passive:
            raise ValueError("Link-state completion requires active interfaces")
        return found[0].name
    raise ValueError("Link-state completion requires a routing design")


def _bidirectional(physical: set[_Physical]) -> bool:
    return all((b, a, remote, local) in physical for a, b, local, remote in physical)


def _link_bindings(
    env, completion: _LinkState, adjacencies: list[AdjacencyExpectation], protocol: str
) -> tuple[set[_Physical], dict[tuple[str, str], set[str]]]:
    interfaces = defaultdict(set)
    physical = set()
    for a in adjacencies:
        if (
            a.protocol != protocol
            or a.local_node not in completion.routers
            or a.remote_node not in completion.routers
        ):
            continue
        physical.add((a.local_node, a.remote_node, a.local_address, a.remote_address))
        key = "--".join(sorted((a.local_node, a.remote_node)))
        interfaces[key, a.local_node].add(_local_interface(env, a, completion))
    if not physical or not _bidirectional(physical):
        raise ValueError(
            "Link-state synthesis requires both directions of every declared link"
        )
    if completion.parallel_links == "reject" and any(
        len(values) != 1 for values in interfaces.values()
    ):
        raise ValueError(
            "Parallel Link-state links require an explicit equal-cost sketch"
        )
    return physical, interfaces


def _state_edges(
    contract: ValidationContract,
    names: dict[str, str],
    physical: set[_Physical],
    protocol: str,
) -> set[tuple[str, str]]:
    state_physical = {
        (a.local_node, a.remote_node, a.local_address, a.remote_address)
        for i in contract.intents
        if (a := i.adjacency) is not None
        and a.protocol == protocol
        and a.local_node in names
        and a.remote_node in names
    }
    if not state_physical <= physical or not _bidirectional(state_physical):
        raise ValueError(
            "Link-state states may only remove declared bidirectional links"
        )
    return {(min(a, b), max(a, b)) for a, b, _, _ in state_physical}


def _link_state(
    completion: _LinkState,
    spec,
    env,
    adjacencies: list[AdjacencyExpectation],
    directory: Path,
    image: str,
) -> RoutingParameters:
    protocol = "isis" if isinstance(completion, IsisLevelCompletion) else "ospf"
    selected, states = _link_requirements(completion, spec)
    physical, interfaces = _link_bindings(env, completion, adjacencies, protocol)
    routers: list[str] = []
    links: list[dict[str, str]] = []
    paths: list[list[str]] = []
    ecmp_paths: list[list[list[str]]] = []
    groups = defaultdict(list)
    # Each operating state has its own graph. Reuse one cost variable per link.
    for index, (state, contract) in enumerate(sorted(states.items())):
        names = {node: f"s{index}_{node}" for node in completion.routers}
        routers.extend(names.values())
        edges = _state_edges(contract, names, physical, protocol)
        for a, b in sorted(edges, key="--".join):
            key = f"{a}--{b}"
            state_id = f"{state}:{key}"
            links.append(dict(id=state_id, source=names[a], target=names[b]))
            groups[key].append(state_id)
        for r in selected:
            by_endpoints = defaultdict(list)
            for path in r.paths_in(state):
                if any(
                    tuple(sorted((a, b))) not in edges
                    for a, b in zip(path, path[1:], strict=False)
                ):
                    raise ValueError("Link-state path traverses an undeclared link")
                by_endpoints[path[0], path[-1]].append([names[node] for node in path])
            for choices in by_endpoints.values():
                if len(choices) == 1:
                    paths.append(choices[0])
                else:
                    ecmp_paths.append(choices)
    payload = dict(
        kind="ospf_area",
        routers=routers,
        links=links,
        paths=paths,
        ecmp_paths=ecmp_paths,
        cost_groups=list(groups.values()),
    )
    result = run_netcomplete(
        payload, directory, image=image, timeout=spec.solver_timeout_sec
    )
    if set(result) != {link["id"] for link in links} or any(
        len({result[name] for name in group}) != 1 for group in groups.values()
    ):
        raise ValueError("Incomplete or inconsistent Link-state cost solution")
    costs = (
        (node, interface, result[groups[key][0]])
        for (key, node), names_for_node in sorted(interfaces.items())
        for interface in sorted(names_for_node)
    )
    if isinstance(completion, IsisLevelCompletion):
        return RoutingParameters(
            isis_metrics=tuple(
                IsisMetric(node=n, interface=i, metric=c) for n, i, c in costs
            )
        )
    return RoutingParameters(
        ospf_costs=tuple(OspfCost(node=n, interface=i, cost=c) for n, i, c in costs)
    )


def _complete_imports(
    selected: list[BgpSelectionRequirement],
    peers: Sequence[BgpImportPeer],
    directory: Path,
    image: str,
    timeout: float,
) -> RoutingParameters:
    if not peers:
        raise ValueError("BGP import completion requires a declared session sketch")
    by_node = defaultdict(list)
    for requirement in selected:
        by_node[requirement.node].append(requirement)
    by_peer_node = defaultdict(list)
    for peer in peers:
        by_peer_node[peer.node].append(peer)
    imports = []
    for index, (node, requirements) in enumerate(sorted(by_node.items())):
        neighbors = by_peer_node[node]
        if not neighbors or len({p.local_asn for p in neighbors}) != 1:
            raise ValueError("BGP completion requires one local ASN per node")
        prefixes = [r.prefix for r in requirements]
        if len(prefixes) != len(set(prefixes)):
            raise ValueError("BGP selection must be unique per node and prefix")
        interfaces = {p.interface for p in neighbors}
        if any(not interfaces.issuperset(r.candidates) for r in requirements):
            raise ValueError("BGP selection references an unknown sketch neighbor")
        payload = dict(
            kind="bgp_import_order",
            asn=neighbors[0].local_asn,
            local_prefixes=[],
            peers=[
                dict(
                    name=p.interface,
                    asn=p.remote_asn,
                    relationship="provider",
                    prefixes=prefixes,
                )
                for p in neighbors
            ],
            exit_preferences=[
                dict(prefix=r.prefix, peers=r.candidates) for r in requirements
            ],
        )
        result = run_netcomplete(
            payload,
            directory / f"node-{index}",
            image=image,
            timeout=timeout,
        )
        imports.extend(_solved_imports(result, node, requirements, interfaces))
    return RoutingParameters(import_preferences=tuple(imports))


def _solved_imports(
    result: list[dict],
    node: str,
    requirements: list[BgpSelectionRequirement],
    interfaces: set[str],
) -> list[ImportPreference]:
    expected = {(peer, r.prefix) for peer in interfaces for r in requirements}
    terms = {}
    for policy in result:
        for term in policy["import_terms"]:
            key = policy["peer"], term["prefix"]
            if key in terms:
                raise ValueError("Incomplete prefix-specific BGP import solution")
            terms[key] = term
    if terms.keys() != expected:
        raise ValueError("Incomplete prefix-specific BGP import solution")
    for requirement in requirements:
        if any(
            terms[peer, requirement.prefix]["permit"]
            != (peer in requirement.candidates)
            for peer in interfaces
        ):
            raise ValueError(
                "Solved BGP imports differ from the original admissible neighbors"
            )
        preferences = [
            terms[c, requirement.prefix]["local_preference"]
            for c in requirement.candidates
        ]
        if any(
            a is None or b is None or a <= b
            for a, b in zip(preferences, preferences[1:], strict=False)
        ):
            raise ValueError("Solved BGP preferences violate the original ordering")
    return [
        ImportPreference(
            node=node,
            interface=peer,
            prefix=prefix,
            permit=term["permit"],
            local_preference=term["local_preference"],
        )
        for (peer, prefix), term in terms.items()
    ]
