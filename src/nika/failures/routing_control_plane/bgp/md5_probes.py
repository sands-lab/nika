"""One BGP peer loses the target's advertised paths after TCP MD5 disagrees."""

from __future__ import annotations

import time
from typing import Any

from nika.failures.routing_control_plane.bgp_probes import bgp_baseline
from nika.failures.support.routing_adjacencies import is_up, read_view, routing_plan
from nika.platforms import platform_fault_ops, router_fault_ops
from nika.probes.results import build_verify_result
from nika.probes.routing import host_addresses
from nika.utils.polling import wait_until
from nika.validation.symptom.tcp_counters import tcp_ext_counters


def tcp_md5_counters(netstat: str) -> dict[str, int]:
    return tcp_ext_counters(
        netstat, "TCPMD5NotFound", "TCPMD5Unexpected", "TCPMD5Failure"
    )


def _kernel_errors(failure: Any, host: str) -> dict[str, int]:
    if router_fault_ops(failure, host) is not None:
        return {}
    command = (
        "ip netns exec srbase-default cat /proc/net/netstat"
        if failure.runtime.backend == "containerlab"
        else "cat /proc/net/netstat"
    )
    counters = tcp_md5_counters(failure.runtime.exec(host, command))
    if not counters:
        raise ValueError(f"Unreadable TCP MD5 counters on {host!r}")
    return counters


def _received_prefixes(failure: Any, router: str, peer: str) -> set[str]:
    return platform_fault_ops(
        failure, router, "bgp_received_prefixes"
    ).bgp_received_prefixes(peer)


def md5_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Record an established remote peer and the target's routes learned by it."""
    peer = failure.select_neighbor(params)
    ok, details = bgp_baseline(failure, params)
    if not ok:
        return False, details
    plan = routing_plan(failure)
    if not plan:
        return False, {"error": "no_healthy_adjacency_baseline", **details}
    for key in plan["up"]:
        _, observer, local_address = key.split("|")
        ops = router_fault_ops(failure, observer)
        addresses = (
            ops.ipv4_addresses() if ops else host_addresses(failure.runtime, observer)
        )
        if peer not in addresses:
            continue
        prefixes: set[str] = set()

        def advertised(observer=observer, local_address=local_address):
            nonlocal prefixes
            prefixes = _received_prefixes(failure, observer, local_address)
            return bool(prefixes)

        wait_until(advertised, 60, interval_s=3)
        failure._audit_md5 = {
            "key": key,
            "observer": observer,
            "local_address": local_address,
            "prefixes": sorted(prefixes),
            "kernel_md5_before": _kernel_errors(failure, params.host_name),
        }
        return bool(prefixes), {**failure._audit_md5, "neighbor_ip": peer}
    return False, {"error": "no_remote_peer", "neighbor_ip": peer, **details}


def md5_paths_withdrawn(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The selected remote session goes down and withdraws the target's paths."""
    base = getattr(failure, "_audit_md5", None)
    if not base:
        return False, {"error": "no_healthy_md5_baseline"}
    reading: dict[str, Any] = {}
    started = time.monotonic()

    def withdrawn():
        plan = routing_plan(failure)
        if not plan:
            return False
        states, _, errors = read_view(failure, params.host_name, plan)
        prefixes = _received_prefixes(failure, base["observer"], base["local_address"])
        lost = sorted(set(base["prefixes"]) - prefixes)
        counters = _kernel_errors(failure, params.host_name)
        before = base["kernel_md5_before"]
        # A local reset alone also withdraws routes. Require a rejected TCP
        # segment on FRR, or a full retry interval on native routers.
        authentication_observed = (
            any(counters.get(key, 0) > value for key, value in before.items())
            if before
            else time.monotonic() - started >= 90
        )
        reading.update(
            kernel_md5_after=counters,
            authentication_observed=authentication_observed,
            state=states.get(base["key"], "absent"),
            lost_prefixes=lost,
            remaining_prefixes=sorted(prefixes),
            errors=errors,
        )
        return (
            bool(lost)
            and not is_up("bgp", states.get(base["key"]))
            and not errors
            and authentication_observed
        )

    ok = wait_until(withdrawn, 240, interval_s=3)
    return ok, build_verify_result(
        failure,
        ok,
        {
            "host": params.host_name,
            "neighbor_ip": failure.neighbor_ip,
            "baseline": base,
            **reading,
        },
    )
