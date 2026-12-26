"""Load-balancer CPU overload symptom probes (test-path only)."""

from __future__ import annotations

from typing import Any

from nika.failures.support.perf_constants import CONTROL_VS_VIP_MAX_RATIO
from nika.failures.support.perf_helpers import (
    HEALTHY_ERROR_RATE_MAX,
    http_samples,
    slower,
)
from nika.probes.network import HttpDownloadStats, http_download_stats, median_float
from nika.probes.results import build_verify_result

_LB_SAMPLES = 10
_LB_TIMEOUT_SEC = 10


def _lb_sample(failure: Any, params: Any) -> dict[str, Any]:
    return {
        name: http_samples(
            failure.runtime,
            params.client_host,
            url,
            samples=_LB_SAMPLES,
            timeout_sec=_LB_TIMEOUT_SEC,
        )
        for name, url in (("vip", params.vip_url), ("control", params.control_url))
    }


def _median_with_timeouts(sample: dict[str, Any]) -> float | None:
    """Median latency counting each failed request as the request timeout."""
    failures = sample["attempts"] - sample["successes"]
    values = [*(sample.get("samples_ms") or []), *[_LB_TIMEOUT_SEC * 1000.0] * failures]
    return median_float(values)


def _backend_from_lb(failure: Any, params: Any) -> HttpDownloadStats:
    """Fetch a VIP upstream directly from the LB host, retrying once."""

    def fetch(max_time_sec: int) -> HttpDownloadStats:
        return http_download_stats(
            failure.runtime,
            params.backend_probe_host,
            params.backend_url,
            max_time_sec=max_time_sec,
            connect_timeout_sec=5,
        )

    result = fetch(15)
    return result if result.ok else fetch(20)


def lb_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The VIP and the parallel web server both answer before the surge."""
    sample = _lb_sample(failure, params)
    failure._audit_lb_baseline = sample
    healthy = all(
        part["error_rate"] <= HEALTHY_ERROR_RATE_MAX for part in sample.values()
    )
    return healthy, sample


def lb_overload(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Requests through the VIP slow down or fail; the parallel server does not."""
    base = getattr(failure, "_audit_lb_baseline", None)
    if not base:
        return False, {"error": "no_healthy_baseline"}
    after = _lb_sample(failure, params)
    degraded = slower(base["vip"], after["vip"])
    # Judge the control relative to the VIP: under business load its absolute
    # latency jitters, but it must stay well below the degraded VIP.
    vip_median = _median_with_timeouts(after["vip"])
    control_median = after["control"].get("median_ms")
    # The backends still answer the LB itself: the queue is in front of NGINX's
    # upstreams, not behind them. One retry absorbs a slow exec in the
    # throttled LB.
    backend_from_lb = _backend_from_lb(failure, params)
    control_ok = bool(
        after["control"]["error_rate"] <= HEALTHY_ERROR_RATE_MAX
        and control_median is not None
        and vip_median is not None
        and control_median < CONTROL_VS_VIP_MAX_RATIO * vip_median
        and backend_from_lb.ok
    )
    lb_cpu = failure._cpu_ratio_of_quota(
        params.host_name,
        quota_cpus=failure._applied_quota(params),
        sample_sec=params.cpu_sample_sec,
    )
    verified = degraded and control_ok
    return verified, build_verify_result(
        failure,
        verified,
        {
            "baseline": base,
            "after": after,
            "degraded": degraded,
            "vip_median_ms_with_timeouts": vip_median,
            "lb_cpu_ratio_of_quota": lb_cpu,
            "applied_cpu_quota": failure._applied_quota(params),
            "backend_from_lb_ok": backend_from_lb.ok,
            "backend_from_lb_http_code": backend_from_lb.http_code,
            "control_ok": control_ok,
        },
    )
