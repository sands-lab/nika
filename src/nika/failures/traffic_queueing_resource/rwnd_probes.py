"""TCP receive-window starvation symptom probes (test-path only)."""

from __future__ import annotations

from typing import Any

from nika.failures.support.perf_helpers import (
    CONTROL_MIN_RATIO,
    RECEIVER_MIN_RWND_SHARE,
    STREAM_RUNS,
    median_rwnd_share,
    start_sink,
    stream,
)
from nika.probes.exec import primary_ipv4
from nika.probes.network import http_download_stats, iperf_throughput_bps, median_float
from nika.probes.results import build_verify_result

_IPERF_RUNS = 3


def _iperf_median(runtime: Any, sender: str, receiver: str, ip: str) -> dict:
    runs = [
        iperf_throughput_bps(runtime, sender, receiver, ip, duration_sec=3)
        for _ in range(_IPERF_RUNS)
    ]
    measured = [bps for bps in runs if bps]
    return {
        "runs_bps": runs,
        "median_bps": median_float(measured) if len(measured) == len(runs) else None,
    }


def _rwnd_control_hosts(failure: Any, params: Any) -> list[str]:
    """Other CORP hosts, those at the receiver's site first, so they share the path.

    Hosts that the scenario's business traffic downloads into are skipped:
    their own transfers come and go, so iperf3 readings to them vary.
    """
    from nika.traffic.workload import BULK_DOWNLOAD

    site = params.host_name.split("_", 1)[0]
    workload = failure.net_env.business_workload()
    busy = {t[0] for t in workload.targets(BULK_DOWNLOAD)} if workload else set()
    hosts = [
        h
        for h in failure.runtime.list_nodes() or []
        if "_pc" in h and h not in {params.host_name, params.sender_host, *busy}
    ]
    return sorted(
        hosts, key=lambda h: ("corp" not in h, not h.startswith(f"{site}_"), h)
    )


def rwnd_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    runtime = failure.runtime
    receiver_ip = primary_ipv4(runtime, params.host_name)
    if not receiver_ip:
        return False, {"error": "no_receiver_ip"}
    path = _iperf_median(runtime, params.sender_host, params.host_name, receiver_ip)
    # The first host the sender can stream to is the control receiver.
    tried: list[str] = []
    control = control_ip = None
    control_path: dict[str, Any] = {"median_bps": None}
    for candidate in _rwnd_control_hosts(failure, params)[:4]:
        tried.append(candidate)
        candidate_ip = primary_ipv4(runtime, candidate)
        if not candidate_ip:
            continue
        control_path = _iperf_median(
            runtime, params.sender_host, candidate, candidate_ip
        )
        if control_path["median_bps"]:
            control, control_ip = candidate, candidate_ip
            break
    sample = {
        "receiver": params.host_name,
        "receiver_ip": receiver_ip,
        "control": control,
        "control_ip": control_ip,
        "control_candidates_tried": tried,
        "path": path,
        "control_path": control_path,
    }
    failure._audit_rwnd_baseline = sample
    healthy = bool(
        sample["path"]["median_bps"] and sample["control_path"]["median_bps"]
    )
    return healthy, sample


def rwnd_limited(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Bulk TCP into the receiver is window-bound; another receiver is not.

    Throughput against the healthy iperf3 reading is reported, not judged.
    """
    base = getattr(failure, "_audit_rwnd_baseline", None)
    if not base:
        return False, {"error": "no_healthy_baseline"}
    runtime = failure.runtime
    path = _iperf_median(
        runtime, params.sender_host, params.host_name, base["receiver_ip"]
    )
    control = _iperf_median(
        runtime, params.sender_host, base["control"], base["control_ip"]
    )
    small = http_download_stats(
        runtime, params.host_name, params.small_url, max_time_sec=30
    )
    # The decision reads the probe stream's own sender-side tcp_info: the
    # share of its busy time spent waiting on the receiver's window does not
    # move with host load or the receiver's own business traffic, as the
    # throughput ratio against a healthy iperf3 median does. The sink starts
    # after inject so its socket takes the receive buffer the fault set.
    start_sink(runtime, params.host_name)
    streams = [
        stream(runtime, params.sender_host, base["receiver_ip"])
        for _ in range(STREAM_RUNS)
    ]
    streams_ok = all(s["ok"] for s in streams)
    rwnd_share = median_rwnd_share(streams) if streams_ok else None

    def ratio(now: dict, before: dict) -> float | None:
        if now["median_bps"] is None or not before["median_bps"]:
            return None
        return now["median_bps"] / before["median_bps"]

    path_ratio = ratio(path, base["path"])
    control_ratio = ratio(control, base["control_path"])
    control_ok = bool(
        small.ok and control_ratio is not None and control_ratio >= CONTROL_MIN_RATIO
    )
    verified = bool(
        rwnd_share is not None and rwnd_share >= RECEIVER_MIN_RWND_SHARE and control_ok
    )
    return verified, build_verify_result(
        failure,
        verified,
        {
            "baseline": base,
            "path": path,
            "control_path": control,
            "throughput_ratio": path_ratio,
            "control_throughput_ratio": control_ratio,
            "streams": streams,
            "rwnd_limited_share": rwnd_share,
            "small_http_ok": small.ok,
            "control_ok": control_ok,
        },
    )
