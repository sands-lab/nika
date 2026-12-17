"""BGP origin-hijack symptom probes (test-path only)."""

from __future__ import annotations

import ipaddress
import time
from typing import Any

from nika.failures.support.bgp_routes import (
    from_router,
    local_asn,
    prefix_paths,
    router_addresses,
)
from nika.failures.support.oracle import srl_cli
from nika.net_env.net_env_pool import get_probe_path
from nika.probes.network import ping_stats
from nika.probes.results import build_verify_result
from nika.service.containerlab.srl_api import srl_bgp_prefix_paths
from nika.traffic.matrix.models import stub_host_name

_ROUTE_WAIT_SEC = 60.0
_POLL_SEC = 3.0


def _hijack_target(failure: Any, params: Any) -> str:
    return str(params.target_network or failure._default_target_network())


def _hijack_observer(failure: Any, params: Any) -> tuple[str | None, str | None]:
    """Remote router that should learn the hijack, and a host routed through it."""
    observer = getattr(params, "symptom_host", None)
    if not observer:
        return None, None
    host = getattr(params, "observer_host", None) or stub_host_name(observer)
    return observer, host if host in failure.runtime.list_nodes() else None


def _hijack_reading(failure: Any, params: Any) -> dict[str, Any]:
    runtime = failure.runtime
    target = _hijack_target(failure, params)
    observer, stub = _hijack_observer(failure, params)
    reading: dict[str, Any] = {
        "target": target,
        "hijacker": params.host_name,
        "observer": observer,
        "observer_host": stub,
    }
    if observer is None:
        reading["error"] = "no_remote_observer_for_hijack"
        return reading
    hijacker_addrs = router_addresses(failure, params.host_name)
    if hijacker_addrs is None:
        reading["error"] = f"address_query_failed_on_{params.host_name}"
        return reading
    # The hijacker also holds the target address; it does not identify the hijacker.
    net = ipaddress.ip_network(target, strict=False)
    hijacker_addrs = {a for a in hijacker_addrs if ipaddress.ip_address(a) not in net}
    if srl_cli(failure.net_env, observer):
        try:
            paths = srl_bgp_prefix_paths(
                runtime.lab_api.srl_exec_cli(
                    observer,
                    "info from state network-instance default bgp-rib | as json",
                ),
                target,
            )
        except Exception:  # noqa: BLE001 - unreadable is distinct from an empty RIB
            paths = None
    else:
        paths = prefix_paths(failure, observer, target)
    reading["paths"] = paths
    if paths is None:
        reading["error"] = f"bgp_query_failed_on_{observer}"
        return reading
    # Behind an eBGP hub that rewrites the next hop, the hijacker's AS as the
    # path origin identifies it (``from_router``).
    if srl_cli(failure.net_env, params.host_name):
        try:
            hijacker_asn = runtime.lab_api.srl_get_bgp_as(params.host_name)
            observer_asn = runtime.lab_api.srl_get_bgp_as(observer)
        except Exception:  # noqa: BLE001 - unreadable identity cannot identify an origin
            reading["error"] = "srl_bgp_identity_query_failed"
            return reading
    else:
        hijacker_asn = local_asn(failure, params.host_name)
        observer_asn = local_asn(failure, observer)
    for router, asn in ((params.host_name, hijacker_asn), (observer, observer_asn)):
        if asn is None:
            reading["error"] = f"bgp_query_failed_on_{router}"
            return reading
    reading["best_via_hijacker"] = any(
        path["best"] and from_router(path, hijacker_addrs, hijacker_asn, observer_asn)
        for path in paths
    )
    probe_ip = getattr(params, "probe_dst_ip", None) or str(next(net.hosts()))
    reading["probe_ip"] = probe_ip
    if stub is not None:
        stats = ping_stats(runtime, stub, probe_ip, count=5, interval_sec=0.2)
        reading["host_reaches_target"] = stats.received > 0
        reading["host_ping_received"] = stats.received
        # Localization control: the same host still reaches the scenario's
        # default destination, which lies outside the hijacked prefix.
        path = get_probe_path(failure.scenario_name or "", net_env=failure.net_env)
        control_ip = path.dst_ip if path is not None else None
        if control_ip and ipaddress.ip_address(control_ip) not in net:
            stats = ping_stats(runtime, stub, control_ip, count=5, interval_sec=0.2)
            reading["control_ip"] = control_ip
            reading["control_ok"] = stats.received > 0
    return reading


def hijack_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Before inject the observer has no route to the target via the hijacker."""
    reading = _hijack_reading(failure, params)
    ok = "error" not in reading and reading["best_via_hijacker"] is False
    return ok, reading


def hijack_attracts(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The remote observer's best path points at the hijacker and its host's traffic follows."""
    deadline = time.monotonic() + _ROUTE_WAIT_SEC
    while True:
        reading = _hijack_reading(failure, params)
        ok = (
            "error" not in reading
            and reading["best_via_hijacker"] is True
            and reading.get("host_reaches_target") is True
            and reading.get("control_ok") is not False
        )
        if ok or "error" in reading or time.monotonic() >= deadline:
            break
        time.sleep(_POLL_SEC)
    return ok, build_verify_result(failure, ok, reading)
