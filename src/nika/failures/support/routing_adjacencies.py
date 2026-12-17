"""Shared routing adjacency observation engine for symptom probes.

Reads remote OSPF, IS-IS, and BGP neighbor state from peers around a faulted
router, records a healthy baseline before injection, and polls until the
relevant protocol timers expire.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from typing import Any

from nika.failures.support import audit_state
from nika.failures.support.oracle import srl_cli
from nika.failures.support.routing_state import (
    facing_interfaces,
    lab_routers,
)
from nika.failures.support.routing_state import (
    isis_neighbors as _isis_neighbors,
)
from nika.failures.support.routing_state import (
    native_profile as _native_profile,
)
from nika.platforms.fault_ops import profile_routes_with_frr, router_fault_ops
from nika.probes.results import build_verify_result
from nika.probes.routing import (
    BGP_SLACK_SEC as _BGP_SLACK_SEC,
)
from nika.probes.routing import (
    IGP_WAIT_SEC as _IGP_WAIT_SEC,
)
from nika.probes.routing import (
    POLL_SEC as _POLL_SEC,
)
from nika.probes.routing import (
    bgp_neighbors,
    host_addresses,
)
from nika.probes.routing import (
    ospf_neighbors as _ospf_neighbors,
)

_UP = {"ospf": "full", "isis": "up", "bgp": "established"}


def bgp_speakers_of(failure: Any, host: str) -> list[str]:
    """Routers that hold a BGP session to ``host``.

    ISP labs list every session in their inventory. Other labs are scanned in
    full, and routers without a session to ``host`` drop out at baseline.
    """
    inventory = getattr(failure.net_env, "inventory", None)
    bgp = inventory.get("bgp") if isinstance(inventory, dict) else None
    sessions = bgp.get("sessions") if isinstance(bgp, dict) else None
    if sessions:
        return sorted(
            {
                str(s["local_device"])
                for s in sessions
                if s.get("remote_device") == host and s.get("local_device")
            }
        )
    return sorted(set(lab_routers(failure)) - {host}) + _cluster_bgp_speakers(failure)


def _cluster_bgp_speakers(failure: Any) -> list[str]:
    """In-cluster BGP speakers (MetalLB in FRR mode) as ``pod:<node>/<ns>/<pod>``."""
    from nika.failures.support.kubernetes.base import control_node_from_net_env

    k8s = getattr(failure.runtime, "lab_api", None)
    control = control_node_from_net_env(failure.net_env)
    if not control or k8s is None or not hasattr(k8s, "kubectl_json"):
        return []
    try:
        pods = k8s.kubectl_json(control, "get pods -A -l component=speaker")
    except Exception:  # noqa: BLE001 - a cluster without MetalLB has no speakers
        return []
    return sorted(
        f"pod:{control}/{item['metadata']['namespace']}/{item['metadata']['name']}"
        for item in pods.get("items", [])
    )


def _isis_identity_ids(failure: Any, host: str) -> set[str]:
    """Names and system IDs remote IS-IS neighbors may use for ``host``."""
    ids = {host}
    plan = getattr(getattr(failure, "net_env", None), "plan", None)
    node = next(
        (item for item in getattr(plan, "nodes", ()) if item.device_name == host),
        None,
    )
    if node is None:
        return ids
    from nika.net_env.routing.igp.frr import isis_net_from_router_id

    parts = isis_net_from_router_id(node.router_id).split(".")
    ids.add(".".join(parts[2:5]))
    return ids


def is_up(protocol: str, state: str | None) -> bool:
    return bool(state) and str(state).lower().startswith(_UP[protocol])


def read_view(
    failure: Any, host: str, plan: dict[str, Any]
) -> tuple[dict[str, str], dict[str, dict], list[str]]:
    """Current state of every planned remote adjacency, keyed ``proto|router|peer``."""
    runtime = failure.runtime
    states: dict[str, str] = {}
    notes: dict[str, dict] = {}
    errors: list[str] = []
    addrs = set(plan["host_addresses"])
    facing = {router: set(intfs) for router, intfs in plan["facing"].items()}
    for router in plan.get("ospf", []):
        ops = router_fault_ops(failure, router)
        rows = (
            [
                {
                    "router_id": n.router_id,
                    "address": n.address,
                    "state": n.state,
                    "iface": n.interface,
                }
                for n in ops.ospf_neighbors()
            ]
            if ops is not None and not profile_routes_with_frr(ops.profile)
            else _ospf_neighbors(
                runtime,
                router,
                profile="nokia_srlinux"
                if srl_cli(failure.net_env, router)
                else _native_profile(failure, router),
            )
        )
        if rows is None:
            errors.append(f"ospf query failed on {router}")
            continue
        for row in rows:
            if row["address"] in addrs:
                states[f"ospf|{router}|{row['address']}"] = row["state"]
    host_ids = set(plan.get("host_ids") or (host,))
    for router in plan.get("isis", []):
        rows = _isis_neighbors(
            runtime,
            router,
            profile="nokia_srlinux"
            if srl_cli(failure.net_env, router)
            else _native_profile(failure, router),
        )
        if rows is None:
            errors.append(f"isis query failed on {router}")
            continue
        for row in rows:
            if row["system"] in host_ids:
                states[f"isis|{router}|{row['intf']}"] = row["state"]
    for router in plan.get("bgp", []):
        ops = (
            router_fault_ops(failure, router) if not router.startswith("pod:") else None
        )
        if ops is not None and not profile_routes_with_frr(ops.profile):
            established = ops.bgp_established_peers() & addrs
            for peer in established:
                states[f"bgp|{router}|{peer}"] = "Established"
            for key in plan.get("up", []):
                protocol, observer, peer = key.split("|")
                if (
                    protocol == "bgp"
                    and observer == router
                    and peer not in established
                    and ops.supports("bgp_last_notification")
                ):
                    notes[key] = {"notification": ops.bgp_last_notification(peer)}
            continue
        peers = bgp_neighbors(runtime, router)
        if peers is None:
            errors.append(f"bgp query failed on {router}")
            continue
        for key, peer in peers.items():
            if (
                key in addrs
                or key in facing.get(router, set())
                or peer.get("hostname") == host
            ):
                states[f"bgp|{router}|{key}"] = peer["state"]
                notes[f"bgp|{router}|{key}"] = peer
    return states, notes, errors


def adjacency_baseline(
    failure: Any,
    host: str,
    protocols: Iterable[str],
    *,
    bgp_observers: list[str] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Record which neighbors hold an up adjacency with ``host`` before inject."""
    facing = facing_interfaces(failure, host)
    wanted = set(protocols)
    ops = router_fault_ops(failure, host)
    addresses = (
        ops.ipv4_addresses()
        if ops is not None
        else host_addresses(failure.runtime, host)
    )
    plan: dict[str, Any] = {
        "host_addresses": sorted(addresses),
        "facing": {router: sorted(intfs) for router, intfs in facing.items()},
        "host_ids": sorted(_isis_identity_ids(failure, host)),
    }
    for protocol in ("ospf", "isis"):
        if protocol in wanted:
            plan[protocol] = sorted(facing)
    if "bgp" in wanted:
        plan["bgp"] = bgp_observers or bgp_speakers_of(failure, host)
    states, notes, _errors = read_view(failure, host, plan)
    # Retain only routers with an observed adjacency to the target.
    for protocol in ("ospf", "isis", "bgp"):
        if protocol in wanted:
            plan[protocol] = sorted(
                {key.split("|")[1] for key in states if key.startswith(protocol + "|")}
            )
    up = sorted(key for key, state in states.items() if is_up(key.split("|")[0], state))
    hold = [
        int(note["hold_ms"]) / 1000.0
        for key, note in notes.items()
        if key in up and isinstance(note.get("hold_ms"), int)
    ]
    plan["bgp_hold_sec"] = max(hold) if hold else None
    retry = [
        int(note["connect_retry"])
        for key, note in notes.items()
        if key in up and isinstance(note.get("connect_retry"), int)
    ]
    plan["bgp_connect_retry_sec"] = max(retry) if retry else None
    plan["up"] = up
    audit_state(failure)["routing_plan"] = {"host": host, **plan}
    ok = bool(up) and bool(plan["host_addresses"])
    return ok, {
        "host": host,
        "observers": {p: plan.get(p, []) for p in ("ospf", "isis", "bgp")},
        "adjacencies_up": up,
        "states": states,
    }


def routing_plan(failure: Any) -> dict[str, Any] | None:
    """Return the recorded adjacency baseline plan for ``failure``, if any."""
    plan = audit_state(failure).get("routing_plan")
    return plan if isinstance(plan, dict) else None


def watch_adjacencies(
    failure: Any,
    host: str,
    decide: Callable[[list[str], list[str], dict[str, dict]], bool],
    *,
    expect: str,
    confirm_sec: float = 0.0,
    reconnect: bool = False,
) -> tuple[bool, dict[str, Any]]:
    """Poll the baseline's observers until ``decide(lost, kept, notes)`` holds.

    Polling stops at the protocol's timer bound (OSPF dead / IS-IS hold, or the
    negotiated BGP hold time). ``reconnect`` adds the observers' BGP
    ConnectRetry timer, for outcomes that need a peer to open a new session.
    ``confirm_sec`` requires the outcome to hold for that long, so a transient
    outage is not read as the fault. A query that fails on any observer makes
    that read inconclusive.
    """
    plan = routing_plan(failure)
    if not isinstance(plan, dict) or plan.get("host") != host:
        return False, {"error": "no_healthy_adjacency_baseline", "host": host}
    protocols = {key.split("|")[0] for key in plan["up"]}
    wait = _IGP_WAIT_SEC if protocols & {"ospf", "isis"} else 0.0
    if "bgp" in protocols:
        wait = max(wait, float(plan.get("bgp_hold_sec") or 180.0) + _BGP_SLACK_SEC)
        if reconnect:
            wait += float(plan.get("bgp_connect_retry_sec") or 120.0)
    wait += confirm_sec
    started = time.monotonic()
    held_since: float | None = None
    history: list[dict[str, Any]] = []
    while True:
        states, notes, errors = read_view(failure, host, plan)
        lost = [
            key for key in plan["up"] if not is_up(key.split("|")[0], states.get(key))
        ]
        kept = [key for key in plan["up"] if key not in lost]
        elapsed = time.monotonic() - started
        ok = not errors and decide(lost, kept, notes)
        step = {"lost": len(lost), "kept": len(kept), "ok": ok}
        if not history or {k: history[-1][k] for k in step} != step:
            history.append({"t": round(elapsed, 1), **step})
        if ok:
            held_since = elapsed if held_since is None else held_since
            if elapsed - held_since >= confirm_sec:
                break
        else:
            held_since = None
        if elapsed >= wait:
            break
        time.sleep(_POLL_SEC)
    verified = held_since is not None and elapsed - held_since >= confirm_sec
    return verified, build_verify_result(
        failure,
        verified,
        {
            "expect": expect,
            "host": host,
            "adjacencies_up_before": plan["up"],
            "lost": lost,
            "kept": kept,
            "states_after": {key: states.get(key, "absent") for key in plan["up"]},
            "peer_notes": {key: notes[key] for key in lost if key in notes},
            "errors": errors,
            "wait_bound_sec": wait,
            "history": history,
        },
    )


def all_lost(lost: list[str], kept: list[str], _notes: dict) -> bool:
    return bool(lost) and not kept


def some_lost(lost: list[str], kept: list[str], _notes: dict) -> bool:
    return bool(lost)


def one_lost(lost: list[str], _kept: list[str], _notes: dict) -> bool:
    return len(lost) == 1


def bgp_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    return adjacency_baseline(failure, params.host_name, ("bgp",))


def bgp_all_lost(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Every remote BGP peer of the router loses its session."""
    return watch_adjacencies(
        failure, params.host_name, all_lost, expect="every_peer_drops_bgp"
    )


def ospf_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    return adjacency_baseline(failure, params.host_name, ("ospf",))


def ospf_all_lost(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Every remote OSPF neighbor of the router drops its adjacency."""
    return watch_adjacencies(
        failure, params.host_name, all_lost, expect="every_neighbor_drops_ospf"
    )


def routing_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    return adjacency_baseline(failure, params.host_name, ("ospf", "isis", "bgp"))


def routing_all_lost(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Every remote OSPF, IS-IS, or BGP neighbor of the router loses its adjacency."""
    return watch_adjacencies(
        failure, params.host_name, all_lost, expect="every_neighbor_drops_routing"
    )
