"""IS-IS stub-route withdrawal and Hello authentication symptom probes."""

from __future__ import annotations

import re
import time
from typing import Any

from nika.failures.support.routing_state import (
    isis_routes as _isis_routes,
)
from nika.failures.support.routing_state import (
    lab_routers,
)
from nika.failures.support.routing_state import (
    native_profile as _native_profile,
)
from nika.probes.exec import exec_or_empty
from nika.probes.results import build_verify_result
from nika.probes.routing import (
    IGP_WAIT_SEC as _IGP_WAIT_SEC,
)
from nika.probes.routing import (
    POLL_SEC as _POLL_SEC,
)
from nika.probes.routing import (
    normalize_prefix as _prefix,
)
from nika.validation.symptom.routing_adjacencies import (
    _is_up,
    _read_view,
    adjacency_baseline,
)


def _planned_stubs(failure: Any, host: str) -> set[str]:
    """Unique prefixes this router originates in the ISP plan, if present."""
    plan = getattr(getattr(failure, "net_env", None), "plan", None)
    node = next(
        (item for item in getattr(plan, "nodes", ()) if item.device_name == host),
        None,
    )
    if node is None:
        return set()
    prefixes = {_prefix(f"{node.loopback}/32")}
    prefixes.update(_prefix(iface.subnet) for iface in node.interfaces if iface.passive)
    return {prefix for prefix in prefixes if prefix}


def isis_stub_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The router's unique prefixes in IS-IS, plus Up adjacencies with it.

    A prefix counts when the ISP plan assigns it only to this router (loopback
    and passive edge subnets), or when kernel connected routes show the same
    uniqueness. Observers are the other routers that currently install it.
    """
    adj_ok, adj_details = adjacency_baseline(failure, params.host_name, ("isis",))
    routers = lab_routers(failure)
    planned = {router: _planned_stubs(failure, router) for router in routers}
    if any(planned.values()):
        own = planned
    else:
        connected = {
            router: {
                prefix
                for line in exec_or_empty(
                    failure.runtime,
                    router,
                    "ip -4 route show proto kernel scope link",
                    timeout=15,
                ).splitlines()
                if line.strip() and (prefix := _prefix(line.split()[0]))
            }
            for router in routers
        }
        own = {
            owner: prefixes
            - set().union(*(connected[r] for r in routers if r != owner))
            for owner, prefixes in connected.items()
        }
    failure._audit_isis_stubs = None
    routed, unreadable = {}, []
    for router in routers:
        routes = _isis_routes(failure, router)
        if routes is None:
            unreadable.append(router)
        else:
            routed[router] = routes
    if unreadable:
        return False, {"error": "isis_route_query_failed", "routers": unreadable}
    stubs: dict[str, dict[str, list[str]]] = {}
    for owner, prefixes in own.items():
        others = [router for router in routers if router != owner]
        seen = {
            prefix: [r for r in others if prefix in routed[r]]
            for prefix in sorted(prefixes)
        }
        if seen := {prefix: obs for prefix, obs in seen.items() if obs}:
            stubs[owner] = seen
    failure._audit_isis_stubs = {
        "stubs": stubs,
        "adjacencies_up": adj_details.get("adjacencies_up"),
    }
    # Native routers may not expose IPv4 addresses in the Linux namespace
    # (XRd), so adjacency_baseline's host_addresses gate is not required.
    ok = bool(adj_details.get("adjacencies_up")) and params.host_name in stubs
    return ok, {
        "host": params.host_name,
        "stub_routes": stubs,
        "adjacencies_up": adj_details.get("adjacencies_up"),
        "adjacency_baseline_ok": adj_ok,
    }


def isis_stubs_withdrawn(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Metric-style mismatch withdraws every prefix while hellos still work."""
    return _isis_withdrawal(failure, params.host_name, lose_adjacencies=False)


def isis_adj_and_stubs_lost(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Circuit-level mismatch drops adjacencies and withdraws each prefix locally."""
    return _isis_withdrawal(failure, params.host_name, lose_adjacencies=True)


def _isis_withdrawal(
    failure: Any, host: str, *, lose_adjacencies: bool
) -> tuple[bool, dict[str, Any]]:
    audit = getattr(failure, "_audit_isis_stubs", None) or {}
    stubs = audit.get("stubs") or {}
    if host not in stubs:
        return False, {"error": "no_healthy_stub_routes", "host": host}
    plan = getattr(failure, "_audit_routing_plan", None) or {}
    up = plan.get("up", [])
    if not up or plan.get("host") != host:
        return False, {"error": "no_healthy_adjacency_baseline", "host": host}
    routes = stubs[host]
    if lose_adjacencies:
        observers = sorted({key.split("|")[1] for key in up})
        routes = {
            prefix: neighbors
            for prefix, routers in routes.items()
            if (neighbors := [r for r in routers if r in observers])
        }
        if not routes:
            return False, {"error": "no_neighbor_stub_routes", "host": host}
    else:
        observers = sorted({r for routers in routes.values() for r in routers})

    confirm_sec = 10.0
    started = time.monotonic()
    held_since: float | None = None
    while True:
        routed = {router: _isis_routes(failure, router) for router in observers}
        remaining = {
            prefix: [r for r in routers if routed[r] and prefix in routed[r]]
            for prefix, routers in routes.items()
        }
        states, _notes, errors = _read_view(failure, host, plan)
        lost = [key for key in up if not _is_up(key.split("|")[0], states.get(key))]
        elapsed = time.monotonic() - started
        if lose_adjacencies:
            # Stale LSPs can linger. At least one neighbor must lose each prefix.
            withdrawn = len(lost) == len(up) and all(
                len(remaining[prefix]) < len(routers)
                for prefix, routers in routes.items()
            )
        else:
            withdrawn = not lost and not any(remaining.values())
        if withdrawn and not errors and None not in routed.values():
            if held_since is None:
                held_since = elapsed
            if elapsed - held_since >= confirm_sec:
                break
        else:
            held_since = None
        if elapsed >= _IGP_WAIT_SEC + confirm_sec:
            break
        time.sleep(_POLL_SEC)
    verified = held_since is not None and elapsed - held_since >= confirm_sec
    details = {
        "host": host,
        "stub_routes": routes,
        "remaining": remaining,
        "adjacencies_up_before": up,
        "lost": lost,
    }
    if lose_adjacencies:
        details["kept"] = [key for key in up if key not in lost]
    details["errors"] = errors
    return verified, build_verify_result(failure, verified, details)


def _isis_live_interfaces(failure: Any, host: str) -> dict[str, str]:
    """IS-IS circuit states from the running protocol, independent of adjacencies."""
    if (
        failure.runtime.backend == "containerlab"
        and _native_profile(failure, host) is None
    ):
        from nika.service.containerlab.srl_api import srl_linux_intf

        instance = failure.runtime.lab_api.srl_protocol_instance(host, "isis")
        return {
            srl_linux_intf(i["interface-name"]): i["oper-state"].capitalize()
            for i in instance["interface"]
        }
    if _native_profile(failure, host) == "iosxr":
        from nika.service.lab.iosxr_api import CLI_COMMAND

        raw = failure.runtime.exec(
            host, CLI_COMMAND.format(command="show isis interface brief"), timeout=90
        )
        return {
            re.sub(r"^Gi(?=\d)", "GigabitEthernet", name): state
            for name, state in re.findall(
                r"^\s*(\S+)\s+(?:Yes|No)\s+\S+\s+\S+\s+\S+\s+\S+\s+(Up|Down)\b",
                raw,
                re.M,
            )
        }
    raw = failure.runtime.exec(
        host, "vtysh -c 'show isis interface detail'", timeout=30
    )
    states = dict(re.findall(r"Interface: (\S+), State: (\S+), Active", raw))
    if _native_profile(failure, host) == "sonic":
        from nika.net_env.utils.sonic.common import container_iface

        return {container_iface(port): state for port, state in states.items()}
    return states


def isis_authentication_baseline(
    failure: Any, params: Any
) -> tuple[bool, dict[str, Any]]:
    ok, details = isis_stub_baseline(failure, params)
    modes = failure._authentication(params.host_name)
    states = _isis_live_interfaces(failure, params.host_name)
    circuits = sorted(modes)
    failure._audit_isis_hello_circuits = circuits
    details.update({"hello_authentication": modes, "circuit_states": states})
    local_ok, local_view = failure.capture_hello_routing(params)
    details["local_routing"] = local_view
    return (
        ok
        and local_ok
        and bool(circuits)
        and all(modes[c] == "none" and states.get(c) == "Up" for c in circuits),
        details,
    )


def isis_authentication_lost(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    circuits = getattr(failure, "_audit_isis_hello_circuits", [])
    if not circuits:
        return False, {"error": "no_healthy_circuit_baseline", "host": params.host_name}
    ok, result = failure.hello_routing_lost(params)
    states = _isis_live_interfaces(failure, params.host_name)
    running = bool(circuits) and all(states.get(c) == "Up" for c in circuits)
    result.setdefault("details", {})["circuit_states"] = states
    result["details"]["isis_circuits_running"] = running
    result["verified"] = ok and running
    return ok and running, result
