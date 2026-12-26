"""Web DoS symptom probes (test-path only)."""

from __future__ import annotations

import re
from typing import Any

from nika.failures.support.perf_helpers import (
    HEALTHY_ERROR_RATE_MAX,
    http_samples,
    slower,
)
from nika.probes.results import build_verify_result


def _router_hops(runtime: Any, src: str, ip: str) -> int | None:
    """Routers between ``src`` and ``ip``, from the echo reply TTL (Linux sends 64)."""
    match = re.search(r"ttl=(\d+)", runtime.exec(src, f"ping -c 1 -W 2 {ip}"))
    return 64 - int(match.group(1)) if match else None


def _web_dos_ends(failure: Any, params: Any) -> dict[str, Any]:
    """Victim URL, and the other web server nearest to the observer.

    The flood's responses load every link between the victim and the attacker.
    The nearest other server shares the fewest links with them (in dc_clos it
    sits in the observer's pod, off the super-spine links the flood crosses),
    so the control isolates the victim from shared-link congestion.
    """
    runtime = failure.runtime
    observer = params.observer_device or params.attacker_device
    victim_ip = runtime.get_host_ip(params.host_name, with_prefix=False)
    busy = {params.host_name, params.attacker_device, params.observer_device}
    web = list((getattr(failure.net_env, "servers", None) or {}).get("web") or [])
    candidates = []
    for host in sorted(h for h in web if h not in busy):
        ip = runtime.get_host_ip(host, with_prefix=False)
        hops = _router_hops(runtime, observer, ip) if ip else None
        if hops is not None:
            candidates.append((hops, host, ip))
    control = min(candidates) if candidates else None
    return {
        "observer": observer,
        "url": failure._probe_url(params, victim_ip),
        "control_url": f"http://{control[2]}/" if control else None,
        "control_hops": control[0] if control else None,
    }


def _web_dos_sample(failure: Any, params: Any, ends: dict[str, Any]) -> dict:
    return {
        name: http_samples(
            failure.runtime,
            ends["observer"],
            url,
            samples=params.probe_samples,
            timeout_sec=params.probe_timeout_sec,
        )
        for name, url in (("victim", ends["url"]), ("control", ends["control_url"]))
        if url
    }


def web_dos_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    ends = _web_dos_ends(failure, params)
    failure._audit_web_ends = ends
    sample = _web_dos_sample(failure, params, ends)
    failure._audit_web_baseline = sample
    healthy = all(
        part["error_rate"] <= HEALTHY_ERROR_RATE_MAX for part in sample.values()
    )
    return healthy and "control" in sample, {**sample, "ends": ends}


def web_dos(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The victim answers far slower or not at all; another server does not."""
    ends = getattr(failure, "_audit_web_ends", None) or _web_dos_ends(failure, params)
    base = getattr(failure, "_audit_web_baseline", None) or {}
    victim_before = base.get("victim") or failure._baseline
    if victim_before is None:
        return False, {"error": "no_healthy_baseline"}
    after = _web_dos_sample(failure, params, ends)
    degraded = slower(victim_before, after["victim"])
    control_before = base.get("control")
    control_ok = bool(
        control_before
        and "control" in after
        and after["control"]["error_rate"] <= HEALTHY_ERROR_RATE_MAX
        and not slower(control_before, after["control"])
    )
    verified = degraded and control_ok
    return verified, build_verify_result(
        failure,
        verified,
        {
            "ends": ends,
            "baseline": base or {"victim": victim_before},
            "after": after,
            "degraded": degraded,
            "control_ok": control_ok,
        },
    )
