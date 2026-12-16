"""Shared helpers for failure-owned benchmark inject targets.

Failures declare benchmark targets through ``Failure`` hooks
(``benchmark_inject_params`` / ``benchmark_inject_options`` /
``validate_benchmark_inject``); the benchmark workflow builds the contexts
below and dispatches. Hooks draw only from ``ctx.rng`` so generated cases stay
reproducible. ``nika.failures.registry`` imports this module at load time, so
registry, RCA and ISP modules are imported lazily inside functions.
"""

from __future__ import annotations

import random
from collections import defaultdict
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from nika.failures.base import Failure
    from nika.net_env.base import NetworkEnvBase


class NoValidTargetError(ValueError):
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
    isp_options: Mapping[str, Any] | None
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


@dataclass(frozen=True)
class InjectValidationContext:
    """Inputs for validating one benchmark row against its topology."""

    scenario: str
    canonical: str
    topo_size: str
    isp_options: Mapping[str, Any] | None
    net_env: NetworkEnvBase
    devices: Set[str]
    ifaces_by_device: Mapping[str, Sequence[str]]


@dataclass(frozen=True)
class MultiInjectContext:
    """Inputs for coordinating the per-failure params of one multi-fault case."""

    scenario: str
    topo_size: str
    net_env: NetworkEnvBase
    rng: random.Random
    backend: str


# ----------------------------------------------------------------------
# Node selection
# ----------------------------------------------------------------------


def workload_client(ctx: InjectTargetContext, kind: str) -> str:
    """Pick the client from a workload target in its declared order."""
    workload = ctx.net_env.business_workload()
    targets = workload.targets(kind) if workload else []
    if not targets:
        raise NoValidTargetError(f"{ctx.scenario} declares no {kind} clients.")
    return ctx.rng.choice(targets)[0]


def require_model[T](net_env: NetworkEnvBase, expected: type[T]) -> T:
    model = getattr(net_env, "model", None)
    if not isinstance(model, expected):
        raise NoValidTargetError(
            f"Expected a {expected.__module__}.{expected.__name__} topology."
        )
    return model


def choice(rng: random.Random, pool: list[str] | None, fallback: str) -> str:
    items = pool or []
    if not items:
        return fallback
    return rng.choice(items)


def choice_distinct(
    rng: random.Random, pool: list[str] | None, fallback: str, *, n: int = 2
) -> list[str]:
    items = list(pool or [])
    if len(items) >= n:
        return rng.sample(items, n)
    if not items:
        return [fallback] * n
    if len(items) == 1:
        return [items[0], items[0]]
    return items[:n]


def first(items: list[str] | None) -> str | None:
    return items[0] if items else None


def prefer_named(items: list[str], preferred: str, fallback: str) -> str:
    if preferred in items:
        return preferred
    return first(items) or fallback


def bmv2_leaves(bmv2: list[str]) -> list[str]:
    return [n for n in bmv2 if str(n).startswith("leaf_")]


def arp_l2_endpoint_host(
    roles: dict[str, list[str]], rng: random.Random, *, fallback: str
) -> str:
    """Choose an endpoint from the scenario's declared L2 probe hosts."""
    if "l2_endpoints" not in roles:
        return fallback
    endpoints = roles["l2_endpoints"]
    if not endpoints:
        raise ValueError("scenario declares no l2_endpoints hosts for ARP L2 faults")
    return rng.choice(endpoints)


def role_subset(
    candidates: list[str], roles: dict[str, list[str]], role: str
) -> list[str]:
    """Candidates holding ``role``; every candidate when none does.

    Used for ``bgp_originators`` (routers with BGP ``network`` statements) and
    ``access_routers`` (routers with end hosts, as ``resolve_victim_host()``
    needs): when the topology does not distinguish the role, keep the pool.
    """
    members = set(roles.get(role) or ())
    return [node for node in candidates if node in members] or list(candidates)


def all_device_names(net_env) -> set[str]:
    names: set[str] = (
        set(net_env.lab.machines.keys()) if net_env.lab is not None else set()
    )
    names.update(net_env.hosts or [])
    names.update(net_env.routers or [])
    names.update(net_env.bmv2_switches or [])
    names.update(net_env.ovs_switches or [])
    names.update(net_env.sdn_controllers or [])
    for bucket in (net_env.servers or {}).values():
        names.update(bucket)
    names.update(getattr(net_env, "kubernetes_nodes", []) or [])
    if net_env.lab is None:
        spec = net_env.get_lab_spec()
        if spec is not None:
            names.update(node.name for node in spec.nodes)
    return names


# ----------------------------------------------------------------------
# Interfaces
# ----------------------------------------------------------------------


def loaded_inventory(net_env: Any) -> dict[str, Any]:
    """The net_env's loaded scenario inventory (``{}`` when absent)."""
    inventory = getattr(net_env, "inventory", None)
    return inventory if isinstance(inventory, dict) else {}


def device_interfaces(net_env) -> dict[str, list[str]]:
    from nika.failures.rca.inventory import parse_endpoint, topology_for_targets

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
    net_env,
    device: str,
    backend: str,
) -> str:
    ifaces = device_interfaces(net_env).get(device) or []
    if ifaces:
        return rng.choice(ifaces)
    if backend != "containerlab":
        return "eth0"
    from nika.failures.rca.inventory import first_data_interface

    return first_data_interface(net_env, device)


def first_iface(ifaces: list[str], fallback: str = "eth0") -> str:
    if not ifaces:
        return fallback
    return sorted(ifaces, key=lambda name: (len(name), name))[0]


# ----------------------------------------------------------------------
# Shared probe-path targets
# ----------------------------------------------------------------------


# A Containerlab flap takes the port's carrier down, so the routers reroute at
# once and move traffic back only after the IGP adjacency returns (about 7 s on
# SR Linux IS-IS). An up period longer than that makes every down period an
# outage on the probed path.
CARRIER_FLAP_UP_SEC = "12"


def resolve_link_flap_params(
    ctx: InjectTargetContext, *, backend: str | None = None
) -> dict[str, str]:
    """Pin a flap to the measured probe path."""
    target = ctx.net_env.link_probe_target(ctx)
    if target is None:
        target = {
            "host_name": ctx.host0,
            "intf_name": choice_interface(
                ctx.rng, ctx.net_env, ctx.host0, backend or ctx.backend
            ),
        }
    return {"down_time": "1", "up_time": "1", **target}


def resolve_link_corruption_params(ctx: InjectTargetContext) -> dict[str, str]:
    """Pin corruption to the measured probe path."""
    target = ctx.net_env.link_corruption_target(ctx)
    if target is not None:
        return target
    params = resolve_link_flap_params(ctx)
    params.pop("down_time")
    params.pop("up_time")
    params["corruption_percentage"] = ctx.net_env.LINK_TARGETS.corruption_percentage
    return params


def resolve_path_mtu_target(
    net_env,
    rng: random.Random,
    routers: list[str],
    backend: str,
) -> dict[str, str]:
    """Pick an intermediate L3 egress for real path-MTU reduction."""
    ifaces_by_device = device_interfaces(net_env)
    params: dict[str, str] = {"mtu": "500"}

    egress = net_env.path_mtu_egress(rng, routers, ifaces_by_device)
    if egress is not None:
        params.update(host_name=egress[0], intf_name=egress[1])
        return params

    host = choice(rng, list(routers), "router1")
    params.update(
        host_name=host,
        intf_name=choice_interface(rng, net_env, host, backend),
    )
    return params


# ----------------------------------------------------------------------
# Cross-domain inject targets
# ----------------------------------------------------------------------


def endpoint_target(
    ctx: InjectTargetContext,
    *,
    link: bool = False,
    detach: bool = False,
    l2_endpoint: bool = False,
    with_intf: bool = False,
) -> dict[str, str]:
    """Host or host-attachment target shared by link and host-config faults.

    ``link`` also picks the attachment interface, ``detach`` pins access links
    that stay off the controller fabric, ``l2_endpoint`` anchors on the
    ``l2_endpoints`` role, and ``with_intf`` picks an interface for host faults.
    """
    rng, net_env, backend = ctx.rng, ctx.net_env, ctx.backend
    host = ctx.host0
    if link:
        target = backbone_link_target(ctx)
        if target is not None:
            return target
        target = net_env.link_attachment_target(ctx, detach=detach)
        if target is not None:
            return target
    elif l2_endpoint:
        host = arp_l2_endpoint_host(ctx.roles, rng, fallback=host)
    params = {"host_name": host}
    if link or with_intf:
        params["intf_name"] = choice_interface(rng, net_env, host, backend)
    return params


def backbone_link_target(ctx: InjectTargetContext) -> dict[str, str] | None:
    """Choose a backbone egress and its directional probe, when configured."""
    egress = ctx.net_env.backbone_egress(ctx.rng)
    if egress is None:
        return None
    node, intf = egress
    observers = ctx.net_env.benchmark_link_observers(node, intf)
    if observers is None:
        raise NoValidTargetError(f"No probe for backbone endpoint {node}:{intf}")
    return {"host_name": node, "intf_name": intf, **observers}


def access_router_victim(ctx: InjectTargetContext) -> dict[str, str]:
    """Choose a router with an attached victim host."""
    target = ctx.net_env.access_router_target(ctx.failure, ctx.rng)
    if target is not None:
        return target
    victim_pool = role_subset(ctx.router_pool, ctx.roles, "access_routers")
    return {"host_name": choice(ctx.rng, victim_pool, ctx.router0)}


def dhcp_server_client(ctx: InjectTargetContext) -> dict[str, str]:
    """DHCP server (``host_name``) and one of its clients (``host_name_2``)."""
    host_pool = ctx.host_pool
    client = choice(
        ctx.rng,
        [h for h in host_pool if h != ctx.dhcp0] or host_pool,
        ctx.host0,
    )
    return {"host_name": ctx.dhcp0, "host_name_2": client}


def k8s_control_node(ctx: InjectTargetContext) -> str:
    """Choose a controller to access the Kubernetes API."""
    k8s_nodes = ctx.roles.get("k8s_nodes") or []
    return choice(ctx.rng, ctx.roles.get("k8s_controllers") or k8s_nodes, ctx.host0)


# ----------------------------------------------------------------------
# Validation
# ----------------------------------------------------------------------


def require_role_member(
    ctx: InjectValidationContext,
    failure: str,
    host_name: str | None,
    role: str,
    *,
    reason: str,
) -> None:
    """Reject a router outside ``role`` when the topology distinguishes it."""
    if not host_name:
        return
    routers = ctx.net_env.routers or []
    eligible = role_subset(routers, ctx.net_env.target_roles(), role)
    if eligible != list(routers) and host_name not in eligible:
        raise ValueError(
            f"{failure} host_name={host_name!r} {reason} on "
            f"{ctx.scenario} (topo_size={ctx.topo_size!r}); "
            f"use a leaf router: {eligible}"
        )


def require_node_capability(
    ctx: InjectValidationContext,
    failure: str,
    host_name: str | None,
    capability: str,
) -> None:
    """Reject a target that does not declare ``capability`` (e.g. ``bgp``)."""
    identities = getattr(ctx.net_env, "machine_identities", None) or {}
    identity = identities.get(host_name) if host_name else None
    if identity is not None and capability not in identity.capabilities:
        raise ValueError(
            f"{failure} host_name={host_name!r} does not run {capability} on "
            f"{ctx.scenario} (topo_size={ctx.topo_size!r})."
        )


def require_l2_capability(ctx, failure: str, capability: str) -> None:
    capabilities = getattr(ctx.net_env, "L2_CAPABILITIES", None)
    if capabilities is not None and capability not in capabilities:
        raise ValueError(
            f"{failure} requires unsupported layer-2 capability {capability}"
        )


def same_segment_pairs(net_env) -> list[tuple[str, str]]:
    """Ordered endpoint pairs sharing a scenario-declared layer-2 segment."""
    return [
        (a, b)
        for group in getattr(net_env, "l2_endpoint_groups", ())
        for a in group
        for b in group
        if a != b
    ]


def require_same_segment(ctx, failure, inject):
    pairs = same_segment_pairs(ctx.net_env)
    a, b = inject.get("host_name"), inject.get("host_name_2")
    if pairs and a and b and (a, b) not in pairs:
        raise ValueError(
            f"Inject hosts must share a declared layer-2 segment for {failure}"
        )


def segment_host_pairs(net_env: Any, hosts: list[str]) -> list[tuple[str, str]] | None:
    """Pairs of ``hosts`` on one Layer-2 segment with two more nodes on it.

    An IP or MAC conflict shows only to a third node on the pair's segment,
    so the segment needs an observer and a control besides the pair. A segment
    is a lab link, joined with the links whose ports a node bridges
    (``brctl addif`` in its startup). Nodes that only bridge, holding no
    address, do not count as observers. Returns ``None`` when the lab's links
    are not known offline.
    """
    import re

    from nika.runtime.spec import NodeRole

    lab = getattr(net_env, "lab", None)
    machines = getattr(lab, "machines", None)
    if lab is None or not machines:
        return None
    sources = dict(getattr(net_env, "native_sources", {}) or {})
    roles = getattr(net_env, "machine_identities", {}) or {}
    parent: dict[str, str] = {}

    def find(key: str) -> str:
        while parent.setdefault(key, key) != key:
            key = parent[key]
        return key

    addressed: set[str] = set()
    for name, machine in machines.items():
        path = f"{name}.startup"
        if name in sources:
            text = sources[name][1]
        elif lab.fs.exists(path):
            text = lab.fs.readtext(path)
        else:
            text = ""
        role = getattr(roles.get(name), "role", None)
        if re.search(r"ip (?:addr|address) add ", text) or role in {
            NodeRole.HOST,
            NodeRole.SERVICE,
        }:
            addressed.add(name)
        ports = {f"eth{i}": iface.link.name for i, iface in machine.interfaces.items()}
        links = [
            ports[p]
            for p in re.findall(r"brctl addif \S+ (eth\d+)", text)
            if p in ports
        ]
        for link in links[1:]:
            parent[find(link)] = find(links[0])
    members: dict[str, set[str]] = defaultdict(set)
    for name, machine in machines.items():
        for iface in machine.interfaces.values():
            members[find(iface.link.name)].add(name)
    pairs: list[tuple[str, str]] = []
    for nodes in members.values():
        on_segment = sorted(h for h in hosts if h in nodes)
        for a in on_segment:
            for b in on_segment:
                if a != b and len((nodes & addressed) - {a, b}) >= 2:
                    pairs.append((a, b))
    return list(dict.fromkeys(pairs))


def conflict_hosts(net_env: Any) -> list[str]:
    """End hosts and servers, the devices an address conflict involves."""
    hosts = list(net_env.hosts or [])
    for bucket in (net_env.servers or {}).values():
        hosts += [name for name in bucket or [] if name not in hosts]
    return hosts


def segment_pair_options(ctx: Any, base: dict[str, str]) -> list[dict[str, str]]:
    """Keep a generated conflict pair only if it shares an observed segment.

    Generation-only: published rows are validated without this rule.
    """
    pairs = segment_host_pairs(ctx.net_env, conflict_hosts(ctx.net_env))
    pair = (base.get("host_name"), base.get("host_name_2"))
    return [base] if pairs is None or pair in pairs else []


def require_distinct_hosts(
    ctx: InjectValidationContext,
    failure: str,
    inject: Mapping[str, str],
    *,
    switches: bool = False,
) -> None:
    """Reject ``host_name == host_name_2`` when two candidates exist.

    Candidates are hosts plus servers, or OVS switches with ``switches``.
    """
    host_a = inject.get("host_name")
    host_b = inject.get("host_name_2")
    if not (host_a and host_b and host_a == host_b):
        return
    net_env = ctx.net_env
    if switches:
        candidates = list(net_env.ovs_switches or [])
        noun = "OVS switches"
    else:
        server_hosts: list[str] = []
        for bucket in (net_env.servers or {}).values():
            server_hosts.extend(bucket or [])
        candidates = list(dict.fromkeys(list(net_env.hosts or []) + server_hosts))
        noun = "hosts"
    if len(candidates) >= 2:
        raise ValueError(
            f"Inject devices host_name and host_name_2 must differ for {failure} "
            f"on {ctx.scenario} when multiple {noun} exist"
        )


# ----------------------------------------------------------------------
# Enumeration strategies
# ----------------------------------------------------------------------


def workload_exercises(failure_cls: Any, net_env: Any, inject: Mapping) -> bool:
    """Whether the scenario workload exercises the target ``inject`` depends on.

    True when the failure declares no ``SYMPTOM_WORKLOAD`` or the scenario
    declares no business workload.
    """
    kind = getattr(failure_cls, "SYMPTOM_WORKLOAD", None)
    workload = net_env.business_workload() if kind else None
    if workload is None:
        return True
    target = failure_cls.symptom_workload_target(inject)
    return target is not None and workload.covers(kind, target)


def unique(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    by_key = {tuple(sorted(row.items())): row for row in rows}
    return [by_key[key] for key in sorted(by_key)]


def replace(base: dict[str, str], **values: str) -> dict[str, str]:
    return {**base, **{key: str(value) for key, value in values.items()}}


def role_nodes(net_env: Any, base_node: str) -> list[str]:
    servers = getattr(net_env, "servers", None) or {}
    for nodes in servers.values():
        if base_node in (nodes or []):
            return sorted(nodes)
    pools = (
        getattr(net_env, "kubernetes_nodes", None) or [],
        getattr(net_env, "sdn_controllers", None) or [],
        getattr(net_env, "bmv2_switches", None) or [],
        getattr(net_env, "ovs_switches", None) or [],
        getattr(net_env, "routers", None) or [],
        getattr(net_env, "hosts", None) or [],
    )
    for nodes in pools:
        if base_node not in nodes:
            continue
        if base_node.startswith(("leaf_", "gateway_", "spine_")):
            prefix = base_node.partition("_")[0] + "_"
            return sorted(node for node in nodes if node.startswith(prefix))
        return sorted(nodes)
    return [base_node]


def resource(ctx: InjectTargetContext, base: dict[str, str]):
    """Single root-cause resource of the canonical row, else ``None``."""
    from nika.failures.rca.materialize import ground_truth_for_case

    truth = ground_truth_for_case(
        failure=ctx.failure,
        params=base,
        scenario=ctx.scenario,
        topo_size=ctx.topo_size,
        net_env=ctx.net_env,
    )
    if len(truth.root_causes) != 1:
        return None
    return truth.root_causes[0].resource


_NODE_FIELDS = (
    "host_name",
    "host_name_2",
    "forwarding_device",
    "attacker_device",
    "node_name",
)


def node_target_options(
    failure_cls: type[Failure],
    ctx: InjectTargetContext,
    base: dict[str, str],
    *,
    node: str | None = None,
) -> list[dict[str, str]]:
    """Swap the root-cause node, or ``node``, for every node sharing its role.

    ``failure_cls.benchmark_node_targets`` narrows the candidates and
    ``benchmark_align_option`` adjusts each row.
    """
    if node is None:
        found = resource(ctx, base)
        if found is None or str(found.kind) != "node":
            return [base]
        node = str(found.node or "")
    net_env = ctx.net_env
    field = next((key for key in _NODE_FIELDS if base.get(key) == node), None)
    if field is None:
        return [base]
    targets = failure_cls.benchmark_node_targets(ctx, role_nodes(net_env, node))
    rows: list[dict[str, str]] = []
    for target in targets:
        row = replace(base, **{field: target})
        other = "host_name_2" if field == "host_name" else "host_name"
        if field in {"host_name", "host_name_2"} and row.get(other) == target:
            donor = next(
                (item for item in role_nodes(net_env, node) if item != target), None
            )
            if donor is None:
                continue
            row[other] = donor
        rows.append(failure_cls.benchmark_align_option(ctx, row, field))
    return rows


_PROBE_FIELDS = ("observer_device", "symptom_host", "peer_host", "probe_dst_ip")


def link_target_options(
    ctx: InjectTargetContext, base: dict[str, str], *, point_to_point: bool
) -> list[dict[str, str]]:
    """One row per topology link, keeping the canonical fault settings.

    ``point_to_point`` keeps only links with two endpoints.
    Probe endpoints belong to one link: each row carries its own or none.
    """
    from nika.failures.rca.inventory import (
        iter_link_termination_points,
        parse_endpoint,
    )

    net_env = ctx.net_env
    aux = {
        k: v
        for k, v in base.items()
        if k not in {"host_name", "intf_name", *_PROBE_FIELDS}
    }
    interfaces = device_interfaces(net_env)
    options: list[dict[str, str]] = []
    for _key, raw_endpoints in iter_link_termination_points(net_env):
        parsed = sorted(parse_endpoint(str(item)) for item in raw_endpoints)
        if len(parsed) < 2:
            continue
        if point_to_point and len(parsed) != 2:
            continue
        eligible = [item for item in parsed if item[1] in interfaces.get(item[0], ())]
        node, intf = (eligible or parsed)[0]
        observers = net_env.benchmark_link_observers(node, intf)
        if observers is None:
            continue
        if not observers:
            observers = net_env.link_symptom_targets(node, intf) or {}
        if not observers and (base["host_name"], base.get("intf_name")) in parsed:
            observers = {k: base[k] for k in _PROBE_FIELDS if k in base}
        options.append({**aux, "host_name": node, "intf_name": intf, **observers})
    return unique(options)


def attached_end_hosts(net_env, router: str) -> list[str]:
    """Hosts, services and declared reachability targets on a link of ``router``."""
    from nika.failures.rca.inventory import iter_link_termination_points, parse_endpoint
    from nika.runtime.spec import NodeRole

    identities = getattr(net_env, "machine_identities", None) or {}
    hosts = set()
    for _key, tps in iter_link_termination_points(net_env):
        nodes = {parse_endpoint(str(tp))[0] for tp in tps}
        if router in nodes:
            hosts |= {
                node
                for node in nodes - {router}
                if (
                    getattr(identities.get(node), "role", None)
                    in {NodeRole.HOST, NodeRole.SERVICE}
                    or getattr(identities.get(node), "reachability_target", False)
                )
            }
    return sorted(hosts)


def hosts_behind_router(net_env, router: str) -> list[str]:
    """Hosts and services reached from ``router`` without crossing another router."""
    from collections import deque

    from nika.failures.rca.inventory import iter_link_termination_points, parse_endpoint
    from nika.runtime.spec import NodeRole

    routers = set(net_env.routers or [])
    identities = getattr(net_env, "machine_identities", None) or {}
    adjacency: dict[str, set[str]] = {}
    for _key, tps in iter_link_termination_points(net_env):
        nodes = [parse_endpoint(tp)[0] for tp in tps if parse_endpoint(tp)[0]]
        for node in nodes:
            adjacency.setdefault(node, set()).update(n for n in nodes if n != node)
    seen = {router}
    queue = deque([router])
    hosts = []
    while queue:
        current = queue.popleft()
        for neighbor in sorted(adjacency.get(current, ())):
            if neighbor in seen or neighbor in routers:
                continue
            seen.add(neighbor)
            role = getattr(identities.get(neighbor), "role", None)
            if role in {NodeRole.HOST, NodeRole.SERVICE}:
                hosts.append(neighbor)
            else:
                queue.append(neighbor)
    return hosts
