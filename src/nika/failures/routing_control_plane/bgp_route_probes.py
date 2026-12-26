"""BGP control-plane route symptom probes (RPKI leak, missing advertisement, session policy)."""

from __future__ import annotations

import ipaddress
import time
from collections.abc import Container
from typing import Any

from nika.failures.support.addressing import lab_addresses
from nika.failures.support.bgp_routes import (
    bgp_table,
    from_router,
    local_asn,
    origin_asn,
    prefix_paths,
    router_addresses,
)
from nika.failures.support.routing_adjacencies import bgp_speakers_of
from nika.net_env.net_env_pool import get_probe_path
from nika.platforms.fault_ops import router_fault_ops
from nika.probes.exec import exec_or_empty
from nika.probes.network import ping_stats
from nika.probes.results import build_verify_result
from nika.probes.routing import bgp_neighbors

# BGP UPDATEs propagate in seconds; the bound covers MRAI and RR reflection.
_ROUTE_WAIT_SEC = 60.0
_POLL_SEC = 3.0


# ---------------------------------------------------------------- RPKI leak


def _rpki_reading(failure: Any) -> dict[str, Any]:
    runtime = failure.runtime
    bgp = failure._rpki_bgp_inventory()
    leaker_asn = int(bgp.get("leaker_asn") or 0)
    rov = str(bgp.get("rov_observer") or "")
    non_rov = str(bgp.get("non_rov_observer") or "")
    prefixes = [str(p) for p in bgp.get("leak_prefixes") or []]
    reading: dict[str, Any] = {
        "leaker_asn": leaker_asn,
        "rov_observer": rov,
        "non_rov_observer": non_rov,
        "prefixes": prefixes,
    }
    if not (leaker_asn and rov and non_rov and prefixes):
        reading["error"] = "rpki_inventory_incomplete"
        return reading
    for role, router in (("non_rov", non_rov), ("rov", rov)):
        learned: dict[str, bool] = {}
        for prefix in prefixes:
            paths = prefix_paths(failure, router, prefix)
            if paths is None:
                reading["error"] = f"bgp_query_failed_on_{router}"
                return reading
            learned[prefix] = any(origin_asn(p) == leaker_asn for p in paths)
        reading[f"{role}_learned_leaker_origin"] = learned
    cache = exec_or_empty(runtime, rov, "vtysh -c 'show rpki cache-connection'")
    reading["rov_cache_connected"] = "(connected)" in cache
    return reading


def rpki_leak_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Before inject neither observer holds a leak prefix with the leaker's origin."""
    reading = _rpki_reading(failure)
    ok = (
        "error" not in reading
        and reading["rov_cache_connected"]
        and not any(reading["non_rov_learned_leaker_origin"].values())
        and not any(reading["rov_learned_leaker_origin"].values())
    )
    return ok, reading


def rpki_leak_split(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The non-ROV observer accepts the leaked origin; the ROV observer rejects it."""
    deadline = time.monotonic() + _ROUTE_WAIT_SEC
    while True:
        reading = _rpki_reading(failure)
        ok = (
            "error" not in reading
            and reading["rov_cache_connected"]
            and all(reading["non_rov_learned_leaker_origin"].values())
            and not any(reading["rov_learned_leaker_origin"].values())
        )
        if ok or "error" in reading or time.monotonic() >= deadline:
            break
        time.sleep(_POLL_SEC)
    return ok, build_verify_result(failure, ok, reading)


# ---------------------------------------------------------- missing advertisement


def _advertised_by(
    failure: Any, observer: str, addrs: set[str], asn: int | None
) -> list[str] | None:
    table = bgp_table(failure, observer)
    if table is None or asn is None:
        return None
    if not table:
        return []
    observer_asn = local_asn(failure, observer)
    if observer_asn is None:
        return None
    return sorted(
        prefix
        for prefix, paths in table.items()
        if any(from_router(path, addrs, asn, observer_asn) for path in paths)
    )


def advertisement_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Record the prefixes remote observers learn from the originator before inject."""
    host = params.host_name
    failure._audit_advertised = None
    addrs = router_addresses(failure, host)
    asn = local_asn(failure, host)
    if addrs is None or asn is None:
        return False, {"host": host, "error": f"bgp_identity_query_failed_on_{host}"}
    wanted = getattr(params, "prefix", None)
    prefixes = {str(ipaddress.ip_network(wanted))} if wanted else None
    withdrawal = getattr(failure, "withdrawal_prefixes", None)
    if callable(withdrawal):
        prefixes = withdrawal(params)
        if prefixes is not None and not isinstance(prefixes, Container):
            raise TypeError("withdrawal_prefixes must return a prefix collection")
    observers = (
        [params.symptom_host]
        if getattr(params, "symptom_host", None)
        else bgp_speakers_of(failure, host)
    )
    if not getattr(params, "symptom_host", None):
        identities = failure.net_env.machine_identities
        observers = [
            node
            for node in observers
            if node not in identities or "bgp" in identities[node].capabilities
        ]
    seen: dict[str, list[str]] = {}
    errors: list[str] = []
    for observer in observers:
        if (
            observer.startswith("pod:")
            and bgp_neighbors(failure.runtime, observer) == {}
        ):
            continue
        learned = _advertised_by(failure, observer, addrs, asn)
        if learned is None:
            errors.append(f"bgp_query_failed_on_{observer}")
            continue
        if prefixes:
            learned = [p for p in learned if p in prefixes]
        if learned:
            seen[observer] = learned
    failure._audit_advertised = (
        None
        if errors
        else {
            "host": host,
            "addresses": sorted(addrs),
            "asn": asn,
            "seen": seen,
        }
    )
    ok = not errors and bool(seen)
    return ok, {
        "host": host,
        "asn": asn,
        "observers": seen,
        "errors": errors,
        **_data_path(failure, params),
    }


def _data_path(failure: Any, params: Any) -> dict[str, Any]:
    """Record (not judge) traffic from the observer toward the withdrawn prefix."""
    src = getattr(params, "symptom_host", None)
    dst = getattr(params, "probe_dst_ip", None)
    if not src or not dst:
        return {}
    stats = ping_stats(failure.runtime, src, dst, count=5, interval_sec=0.2)
    return {"data_path": f"{src}->{dst}", "data_path_received": stats.received}


def advertisement_withdrawn(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Every observer loses the originator's route for the baseline prefixes."""
    base = getattr(failure, "_audit_advertised", None)
    if (
        not isinstance(base, dict)
        or base.get("host") != params.host_name
        or not base.get("seen")
    ):
        return False, {"error": "no_healthy_advertisement_baseline"}
    addrs = set(base["addresses"])
    deadline = time.monotonic() + _ROUTE_WAIT_SEC
    while True:
        remaining: dict[str, list[str]] = {}
        errors: list[str] = []
        for observer, prefixes in base["seen"].items():
            learned = _advertised_by(failure, observer, addrs, base["asn"])
            if learned is None:
                errors.append(f"bgp_query_failed_on_{observer}")
                continue
            still = sorted(set(prefixes) & set(learned))
            if still:
                remaining[observer] = still
        ok = not errors and not remaining
        if ok or errors or time.monotonic() >= deadline:
            break
        time.sleep(_POLL_SEC)
    details = {
        "host": params.host_name,
        "learned_before": base["seen"],
        "still_learned": remaining,
        "errors": errors,
        **_data_path(failure, params),
    }
    return ok, build_verify_result(failure, ok, details)


# ------------------------------------------------- session policy missing


def policy_probe_ends(failure: Any, router: str) -> dict[str, Any]:
    """A remote client and the address of an end host behind ``router``."""
    from nika.failures.rca.inventory import iter_link_termination_points, parse_endpoint
    from nika.failures.support.benchmark_targets import attached_end_hosts
    from nika.runtime.spec import NodeRole

    behind = attached_end_hosts(failure.net_env, router)
    if not behind:
        return {"error": "no_end_host_behind_router"}
    topo_size = getattr(failure.net_env, "topo_size", None) or "s"
    path = get_probe_path(failure.scenario_name, topo_size=topo_size)
    identities = failure.net_env.machine_identities or {}

    def facing_address(host: str) -> str | None:
        intf = next(
            (
                parse_endpoint(str(tp))[1]
                for _key, tps in iter_link_termination_points(failure.net_env)
                if {router, host} <= {parse_endpoint(str(tp))[0] for tp in tps}
                for tp in tps
                if parse_endpoint(str(tp))[0] == host
            ),
            None,
        )
        address = intf and dict(addresses_by_host.get(host, [])).get(intf)
        return str(ipaddress.ip_interface(address).ip) if address else None

    addresses_by_host = lab_addresses(failure.runtime)
    addresses = {host: facing_address(host) for host in behind}
    # The scenario's own destination, else a service, else any host: the
    # environment's policy may block traffic between end-user hosts.
    ranked = sorted(
        (host for host in behind if addresses[host]),
        key=lambda host: (
            addresses[host] != getattr(path, "dst_ip", None),
            getattr(identities.get(host), "role", None) is not NodeRole.SERVICE,
            host,
        ),
    )
    others = [
        node
        for node, identity in identities.items()
        if getattr(identity, "role", None) in {NodeRole.HOST, NodeRole.SERVICE}
    ]
    candidates = [getattr(path, "src_host", None), *sorted(others)]
    src = next((n for n in candidates if n and n not in behind), None)
    if not ranked or not src:
        return {"error": "no_remote_client", "behind": behind}
    target = ranked[0]
    address = addresses[target]
    return {"src": src, "dst_host": target, "dst": address}


def session_policy_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Established sessions on the router and a reachable host behind it."""
    ops = router_fault_ops(failure, params.host_name)
    ends = policy_probe_ends(failure, params.host_name)
    if "error" in ends:
        return False, ends
    # A freshly started lab may still be resolving neighbors; read again.
    deadline = time.monotonic() + _ROUTE_WAIT_SEC
    while True:
        peers = sorted(ops.bgp_established_peers()) if ops else []
        loss = ping_stats(
            failure.runtime, ends["src"], ends["dst"], count=10
        ).loss_percent
        if (peers and loss == 0.0) or time.monotonic() >= deadline:
            break
        time.sleep(_POLL_SEC)
    failure._audit_session_policy = {"peers": peers, "ends": ends}
    return bool(peers) and loss == 0.0, {**ends, "peers": peers, "loss": loss}


def session_policy_drops_routes(
    failure: Any, params: Any
) -> tuple[bool, dict[str, Any]]:
    """The sessions stay Established while the host behind the router goes dark."""
    base = getattr(failure, "_audit_session_policy", None)
    if not base:
        return False, {"error": "no_healthy_session_baseline"}
    ops = router_fault_ops(failure, params.host_name)
    ends = base["ends"]
    deadline = time.monotonic() + _ROUTE_WAIT_SEC
    while True:
        loss = ping_stats(
            failure.runtime, ends["src"], ends["dst"], count=5
        ).loss_percent
        peers = sorted(ops.bgp_established_peers()) if ops else []
        verified = loss == 100.0 and set(base["peers"]) <= set(peers)
        if verified or time.monotonic() >= deadline:
            break
        time.sleep(_POLL_SEC)
    return verified, build_verify_result(
        failure,
        verified,
        {**ends, "loss": loss, "peers_before": base["peers"], "peers": peers},
    )
