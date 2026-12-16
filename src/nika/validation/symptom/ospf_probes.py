"""OSPF adjacency, duplicate-router-ID, and cut-edge symptom probes."""

from __future__ import annotations

import ipaddress
import time
from typing import Any

from nika.failures.support.oracle import srl_cli
from nika.failures.support.router_ops import router_fault_ops
from nika.failures.support.routing_state import (
    lab_routers,
)
from nika.failures.support.routing_state import (
    native_profile as _native_profile,
)
from nika.failures.support.routing_state import (
    ospf_routes as _ospf_routes,
)
from nika.probes.exec import exec_or_empty
from nika.probes.network import ping_stats
from nika.probes.results import build_verify_result
from nika.probes.routing import (
    POLL_SEC as _POLL_SEC,
)
from nika.probes.routing import (
    host_addresses,
)
from nika.probes.routing import (
    load_json as _load_json,
)
from nika.probes.routing import (
    ospf_neighbors as _ospf_neighbors,
)
from nika.probes.routing import (
    route_query as _route_query,
)
from nika.validation.symptom.routing_adjacencies import (
    _all_lost,
    _is_up,
    _one_lost,
    _some_lost,
    adjacency_baseline,
    watch_adjacencies,
)

# An LSA flood war between the two routers can run for minutes before one stops.
_DUPLICATE_ID_WAIT_SEC = 240.0
_OSPF_LINK_WAIT_SEC = 90.0


def ospf_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    return adjacency_baseline(failure, params.host_name, ("ospf",))


def ospf_all_lost(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Every remote OSPF neighbor of the router drops its adjacency."""
    return watch_adjacencies(
        failure, params.host_name, _all_lost, expect="every_neighbor_drops_ospf"
    )


def ospf_some_lost(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Some remote OSPF neighbors of the router drop their adjacency."""
    return watch_adjacencies(
        failure, params.host_name, _some_lost, expect="neighbors_drop_ospf"
    )


def ospf_one_lost(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """One remote OSPF neighbor drops its adjacency; the router keeps the others."""
    return watch_adjacencies(
        failure, params.host_name, _one_lost, expect="one_neighbor_drops_ospf"
    )


def _ospf_router_id(failure: Any, router: str) -> str | None:
    ops = router_fault_ops(failure, router)
    if ops is not None:
        return ops.ospf_router_id()
    if failure.runtime.backend == "containerlab":
        return failure.runtime.lab_api.srl_protocol_instance(router, "ospf")[
            "router-id"
        ]
    raw = exec_or_empty(failure.runtime, router, "vtysh -c 'show ip ospf json'")
    return (_load_json(raw) or {}).get("routerId")


def _connected_routes(failure: Any, router: str) -> set[str]:
    ops = router_fault_ops(failure, router)
    if ops is not None:
        return ops.connected_routes()
    if failure.runtime.backend == "containerlab":
        return failure.runtime.lab_api.srl_routes(router, "local")
    out = _route_query(
        failure.runtime, router, "ip -4 route show proto kernel scope link", timeout=15
    )
    if out is None:
        raise ValueError(f"Unreadable connected routes on {router!r}")
    return {line.split()[0] for line in out.splitlines() if line.strip()}


def ospf_stub_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Each router's own subnets, the routers that reach them, and its router ID.

    A subnet counts when exactly one router is attached to it, so transit
    links that the far end also advertises are left out.
    """
    routers = lab_routers(failure)
    connected = {router: _connected_routes(failure, router) for router in routers}
    routed = {router: _ospf_routes(failure, router) for router in routers}
    stubs: dict[str, dict[str, list[str]]] = {}
    for owner, prefixes in connected.items():
        others = [router for router in routers if router != owner]
        own = prefixes - set().union(*(connected[r] for r in others))
        seen = {
            prefix: [r for r in others if prefix in routed[r]] for prefix in sorted(own)
        }
        if seen := {prefix: obs for prefix, obs in seen.items() if obs}:
            stubs[owner] = seen
    # A transit router can share the ID without owning any stub routes.
    router_ids = {router: _ospf_router_id(failure, router) for router in routers}
    failure._audit_ospf_stubs = {"stubs": stubs, "router_ids": router_ids}
    ok = params.host_name in stubs
    return ok, {"host": params.host_name, "stub_routes": stubs}


def ospf_stubs_withdrawn(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The subnets of the router, or of the router whose ID it took, leave OSPF.

    Two routers with one router ID keep only one router-LSA between them, so
    every other router drops the subnets of one of the two.
    """
    audit = getattr(failure, "_audit_ospf_stubs", None) or {}
    stubs = audit.get("stubs") or {}
    host = params.host_name
    if host not in stubs:
        return False, {"error": "no_healthy_stub_routes", "host": host}
    router_id = _ospf_router_id(failure, host)
    twin = next(
        (
            owner
            for owner, owner_id in (audit.get("router_ids") or {}).items()
            if router_id and owner != host and owner_id == router_id
        ),
        None,
    )
    owners = [owner for owner in (host, twin) if owner in stubs]
    observers = sorted(
        {r for owner in owners for obs in stubs[owner].values() for r in obs}
    )

    def withdrawn_owner() -> str | None:
        routed = {router: _ospf_routes(failure, router) for router in observers}
        return next(
            (
                owner
                for owner in owners
                if not any(
                    prefix in routed[r]
                    for prefix, obs in stubs[owner].items()
                    for r in obs
                )
            ),
            None,
        )

    confirm_sec = 10.0
    started = time.monotonic()
    held_since: float | None = None
    while True:
        withdrawn = withdrawn_owner()
        elapsed = time.monotonic() - started
        if withdrawn:
            held_since = elapsed if held_since is None else held_since
            if elapsed - held_since >= confirm_sec:
                break
        else:
            held_since = None
        if elapsed >= _DUPLICATE_ID_WAIT_SEC + confirm_sec:
            withdrawn = None
            break
        time.sleep(_POLL_SEC)
    verified = withdrawn is not None
    return verified, build_verify_result(
        failure,
        verified,
        {
            "host": host,
            "router_id": router_id,
            "same_id_router": twin,
            "withdrawn_owner": withdrawn,
            "stub_routes": {owner: stubs[owner] for owner in owners},
        },
    )


def _ospf_intf_neighbor_full(failure: Any, host: str, intf: str) -> bool | None:
    """Whether ``host:intf`` holds a Full OSPF neighbor (native or FRR)."""
    ops = router_fault_ops(failure, host)
    if ops is not None:
        if not ops.supports("ospf_interface_neighbor_full"):
            return None
        return ops.ospf_interface_neighbor_full(intf)
    rows = _ospf_neighbors(
        failure.runtime,
        host,
        profile="nokia_srlinux"
        if srl_cli(failure.net_env, host)
        else _native_profile(failure, host),
    )
    if rows is None:
        return None
    return any(
        _is_up("ospf", row["state"]) and row.get("iface") == intf for row in rows
    )


def _ospf_cut_edge_ends(failure: Any, host: str, intf: str) -> dict[str, Any]:
    """A host behind the stub router of ``host:intf`` and a host that is not."""
    from nika.failures.support.benchmark_targets import hosts_behind_router
    from nika.failures.support.ospf_topology import ospf_stub_router
    from nika.net_env.net_env_pool import get_probe_path
    from nika.runtime.spec import NodeRole

    stub = ospf_stub_router(failure.net_env, host, intf)
    if stub is None:
        return {"error": "not_a_cut_edge", "host": host, "intf": intf}

    behind = hosts_behind_router(failure.net_env, stub)
    dst_host = None
    dst = None
    for name in behind:
        addrs = sorted(host_addresses(failure.runtime, name))
        if addrs:
            dst_host = name
            dst = addrs[0]
            break
    identities = getattr(failure.net_env, "machine_identities", None) or {}
    topo_size = getattr(failure.net_env, "topo_size", None) or "s"
    path = get_probe_path(failure.scenario_name, topo_size=topo_size)
    behind_set = set(behind)
    candidates = [getattr(path, "src_host", None)]
    candidates.extend(
        sorted(
            node
            for node, identity in identities.items()
            if getattr(identity, "role", None) in {NodeRole.HOST, NodeRole.SERVICE}
        )
    )
    src = next((node for node in candidates if node and node not in behind_set), None)
    if not src or not dst:
        return {
            "error": "no_probe_ends",
            "host": host,
            "intf": intf,
            "stub": stub,
            "behind": behind,
        }
    return {
        "src": src,
        "dst": dst,
        "dst_host": dst_host,
        "stub": stub,
        "behind": behind,
    }


def _wait_for_ospf_path(
    failure: Any, params: Any, ends: dict[str, Any], *, expected_loss: float
) -> tuple[bool, bool | None, float]:
    """Check the same Full adjacency and path on both sides of injection."""
    deadline = time.monotonic() + _OSPF_LINK_WAIT_SEC
    while True:
        full = _ospf_intf_neighbor_full(failure, params.host_name, params.intf_name)
        loss = ping_stats(
            failure.runtime, ends["src"], ends["dst"], count=5, interval_sec=0.2
        ).loss_percent
        ok = full is True and loss == expected_loss
        if ok or time.monotonic() >= deadline:
            return ok, full, loss
        time.sleep(_POLL_SEC)


def ospf_full_unrouted_baseline(
    failure: Any, params: Any
) -> tuple[bool, dict[str, Any]]:
    """Full adjacency on the interface and a host behind the stub is reachable."""
    host, intf = params.host_name, params.intf_name
    ends = _ospf_cut_edge_ends(failure, host, intf)
    if "error" in ends:
        return False, ends
    ok, full, loss = _wait_for_ospf_path(failure, params, ends, expected_loss=0.0)
    failure._audit_ospf_cut_edge = {"host": host, "intf": intf, "full": full, **ends}
    return ok, {**ends, "host": host, "intf": intf, "full": full, "loss": loss}


def ospf_full_unrouted(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The neighbor stays Full while the stub host is no longer reachable."""
    base = getattr(failure, "_audit_ospf_cut_edge", None)
    host, intf = params.host_name, params.intf_name
    if not isinstance(base, dict) or base.get("host") != host:
        return False, {"error": "no_healthy_cut_edge_baseline", "host": host}
    verified, full, loss = _wait_for_ospf_path(
        failure, params, base, expected_loss=100.0
    )
    return verified, build_verify_result(
        failure,
        verified,
        {
            "host": host,
            "intf": intf,
            "src": base["src"],
            "dst": base["dst"],
            "dst_host": base.get("dst_host"),
            "stub": base.get("stub"),
            "full": full,
            "loss": loss,
        },
    )


def ospf_cut_edge_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Record Full neighbors, learned routes, and reachability across the cut edge."""
    ends = _ospf_cut_edge_ends(failure, params.host_name, params.intf_name)
    if "error" in ends:
        return False, ends
    health = failure.link_health(params)
    prefixes = {
        node: [
            prefix
            for prefix in row["routes"]
            if ipaddress.ip_address(ends["dst"]) in ipaddress.ip_network(prefix)
        ]
        for node, row in health.items()
        if node != ends["stub"]
    }
    loss = ping_stats(
        failure.runtime, ends["src"], ends["dst"], count=5, interval_sec=0.2
    ).loss_percent
    ok = (
        all(row["full"] and row["interface_up"] for row in health.values())
        and any(prefixes.values())
        and loss == 0.0
    )
    base = {
        **ends,
        "host": params.host_name,
        "intf": params.intf_name,
        "link": health,
        "destination_routes": prefixes,
        "loss": loss,
    }
    if ok:
        failure._audit_ospf_cut_link = base
    return ok, base


def ospf_timer_mismatch(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Both adjacencies expire, the destination route withdraws, and host pings fail."""
    if not getattr(failure, "_audit_ospf_cut_link", None):
        return False, {"error": "no_healthy_cut_edge_baseline"}
    # The healthy control runs before injection has saved either timer pair.
    original = getattr(failure, "_original_timers", None)
    if original is None:
        original = failure._timers(params.host_name, params.intf_name)
    injected = getattr(failure, "injected_timers", original)
    return _ospf_cut_edge_lost(failure, params, max(original[1], injected[1]) + 60)


def ospf_stub_area_mismatch(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Stub disagreement removes the adjacency, learned routes, and host reachability."""
    return _ospf_cut_edge_lost(failure, params, 120)


def _ospf_cut_edge_lost(
    failure: Any, params: Any, timeout: float
) -> tuple[bool, dict[str, Any]]:
    base = getattr(failure, "_audit_ospf_cut_link", None)
    if not base or (base["host"], base["intf"]) != (params.host_name, params.intf_name):
        return False, {"error": "no_healthy_cut_edge_baseline"}
    deadline = time.monotonic() + timeout
    while True:
        health = failure.link_health(params)
        loss = ping_stats(
            failure.runtime, base["src"], base["dst"], count=5, interval_sec=0.2
        ).loss_percent
        withdrawn = all(
            not (set(prefixes) & set(health[node]["routes"]))
            for node, prefixes in base["destination_routes"].items()
        )
        ok = (
            all(not row["full"] and row["interface_up"] for row in health.values())
            and withdrawn
            and loss == 100.0
        )
        if ok or time.monotonic() >= deadline:
            break
        time.sleep(_POLL_SEC)
    return ok, build_verify_result(
        failure,
        ok,
        {
            "src": base["src"],
            "dst": base["dst"],
            "link": health,
            "loss": loss,
            "destination_routes_withdrawn": withdrawn,
        },
    )
