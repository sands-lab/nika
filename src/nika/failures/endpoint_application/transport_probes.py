"""Sender and receiver CPU contention symptom probes (test-path only)."""

from __future__ import annotations

from typing import Any

from nika.failures.support.perf_constants import (
    SENDER_THROUGHPUT_MAX_RATIO as SENDER_MAX_RATIO,
)
from nika.failures.support.perf_helpers import (
    MAX_LOSS_PERCENT,
    RECEIVER_MAX_THROUGHPUT_RATIO,
    RECEIVER_MIN_RWND_SHARE,
    STREAM_RUNS,
    median_rwnd_share,
    receiver_snapshot,
    start_sink,
    stream,
)
from nika.probes.network import (
    HttpDownloadStats,
    http_download_stats,
    median_float,
    ping_stats,
)
from nika.probes.results import build_verify_result

# On slower paths the receiver can keep its window open but delay ACKs.
# On a quiet path we observed 0-1 per stream healthy and 57-264 under load.
# Compare equal batches because the counter covers the whole network namespace.
_HEALTHY_DELAYED_ACKS_MAX = 2 * STREAM_RUNS
_RECEIVER_MIN_EXTRA_DELAYED_ACKS = 20 * STREAM_RUNS
# On multi-Gbps virtual links three 64 MiB streams finish in ~1.3s, so one
# 80-90 ms host or ONOS JVM slice reaches ~0.06; starved receivers exceed 0.30.
_HEALTHY_STALL_SHARE_MAX = 0.15
_RECEIVER_MIN_STALL_SHARE = 0.3
# Under load the window-limited share rises above a busy baseline by this
# margin, capped so a near-saturated baseline can still be exceeded.
_RWND_SHARE_MARGIN = 0.15
_RWND_SHARE_CAP = 0.85


def _small_object_probe(
    runtime: Any, client_host: str, small_url: str, *, attempts: int = 1
) -> HttpDownloadStats:
    """Fetch the small control object, optionally retrying a transient stall."""
    stats = http_download_stats(
        runtime,
        client_host,
        small_url,
        max_time_sec=60,
        connect_timeout_sec=20,
    )
    for _ in range(max(0, attempts - 1)):
        if stats.ok:
            break
        stats = http_download_stats(
            runtime,
            client_host,
            small_url,
            max_time_sec=60,
            connect_timeout_sec=20,
        )
    return stats


def sender_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Healthy bulk download from the sender's CPU-bound file server."""
    failure._ensure_http_objects(params)
    ping = ping_stats(
        failure.runtime, params.client_host, params.dst_ip, count=10, interval_sec=0.2
    )
    bps, seconds = failure._median_large_stats(params, max_time_sec=300)
    small = _small_object_probe(
        failure.runtime, params.client_host, params.small_url, attempts=1
    )
    failure._baseline_throughput_bps = bps
    failure._baseline_time_s = seconds
    failure._baseline_rtt_ms = ping.rtt_avg_ms
    healthy = bool(
        bps
        and small.ok
        and ping.loss_percent is not None
        and ping.loss_percent <= MAX_LOSS_PERCENT
    )
    return healthy, {
        "throughput_bps": bps,
        "time_s": seconds,
        "small_http_ok": small.ok,
        "small_time_s": small.time_total_s,
        "small_http_code": small.http_code,
        "ping_rtt_ms": ping.rtt_avg_ms,
        "ping_loss_percent": ping.loss_percent,
    }


def sender_contention(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Bulk downloads from the sender slow down; small objects and the path do not."""
    baseline_bps = failure._baseline_throughput_bps
    baseline_time = failure._baseline_time_s
    if not baseline_bps or not baseline_time:
        return False, {"error": "no_healthy_baseline"}
    ping = ping_stats(
        failure.runtime, params.client_host, params.dst_ip, count=10, interval_sec=0.2
    )
    small = _small_object_probe(
        failure.runtime, params.client_host, params.small_url, attempts=2
    )
    bps, seconds, probe_timeout_sec = failure.measure_fault_degradation(params)
    ratio = bps / baseline_bps if bps is not None else None
    # The network path and the server's small objects stay healthy.
    control_ok = bool(
        ping.loss_percent is not None
        and ping.loss_percent <= MAX_LOSS_PERCENT
        and small.ok
    )
    verified = bool(ratio is not None and ratio <= SENDER_MAX_RATIO and control_ok)
    return verified, build_verify_result(
        failure,
        verified,
        {
            "host": params.host_name,
            "client_host": params.client_host,
            "baseline_throughput_bps": baseline_bps,
            "baseline_time_s": baseline_time,
            "baseline_rtt_ms": failure._baseline_rtt_ms,
            "injected_throughput_bps": bps,
            "injected_time_s": seconds,
            "throughput_ratio": ratio,
            "probe_timeout_sec": probe_timeout_sec,
            "small_http_ok": small.ok,
            "small_time_s": small.time_total_s,
            "small_http_code": small.http_code,
            "ping_rtt_ms": ping.rtt_avg_ms,
            "ping_loss_percent": ping.loss_percent,
            "control_ok": control_ok,
        },
    )


def _receiver_streams(
    runtime: Any, sender: str, receiver_ip: str
) -> tuple[list[dict[str, Any]], dict[str, int | None], float | None]:
    before, start = receiver_snapshot(runtime, sender, receiver_ip)
    streams = [stream(runtime, sender, receiver_ip) for _ in range(STREAM_RUNS)]
    after, end = receiver_snapshot(runtime, sender, receiver_ip)
    delta = None
    if before is not None and after is not None and after >= before:
        delta = after - before
    stall_share = None
    if start and end:
        stalled = end[0] - start[0]
        elapsed = end[1] - start[1]
        if elapsed > 0 and 0 <= stalled <= elapsed:
            stall_share = round(stalled / elapsed, 3)
    return streams, {"before": before, "after": after, "delta": delta}, stall_share


def receiver_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    if failure.net_env.RECEIVER_PROBE == "download":
        bps, seconds = failure._median_large_stats(
            params, failure._resolve_large_url(params), max_time_sec=120
        )
        return bool(bps and seconds), {"downloads": failure._last_downloads}
    runtime = failure.runtime
    peers = [
        host for host in failure._resolve_peer_hosts(params) if host != params.host_name
    ]
    if not peers:
        # The receiver can itself be the only HTTP server.
        peers = [
            host
            for host in failure.net_env.target_roles().get("web", [])
            if host != params.host_name
        ]
    receiver_ip = runtime.get_host_ip(params.host_name, with_prefix=False)
    if not peers or not receiver_ip:
        return False, {"error": "no_sender_peer_or_receiver_ip"}
    start_sink(runtime, params.host_name, measure=True)
    streams, acks, stalls = _receiver_streams(runtime, peers[0], receiver_ip)
    rates = [s["bps"] for s in streams if s.get("bps")]
    ping = ping_stats(runtime, peers[0], receiver_ip, count=10, interval_sec=0.2)
    sample = {
        "sender": peers[0],
        "receiver_ip": receiver_ip,
        "delayed_acks": acks,
        "receiver_stall_share": stalls,
        "streams": streams,
        "median_bps": median_float(rates),
        "rwnd_limited_share": median_rwnd_share(streams),
        "ping_loss_percent": ping.loss_percent,
        "ping_rtt_ms": ping.rtt_avg_ms,
    }
    failure._audit_receiver_baseline = sample
    # The window-limited share depends on how fast the path delivers, so a
    # healthy receiver is judged by its own read stalls instead.
    healthy = bool(
        len(rates) == len(streams)
        and ping.loss_percent is not None
        and ping.loss_percent <= MAX_LOSS_PERCENT
        and sample["median_bps"]
        and sample["receiver_stall_share"] is not None
        and sample["receiver_stall_share"] <= _HEALTHY_STALL_SHARE_MAX
    )
    return healthy, sample


def _receiver_download(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    url = failure._resolve_large_url(params)
    bps, seconds = failure._median_large_stats(params, url, max_time_sec=120)
    samples = list(failure._last_downloads)
    baseline = failure._baseline_throughput_bps
    ratio = bps / baseline if bps and baseline else None
    control_bps, _ = failure._median_large_stats(
        params, url, max_time_sec=120, host=failure._control_host(params)
    )
    control_base = failure._control_baseline_bps
    control_ratio = control_bps / control_base if control_bps and control_base else None
    # The download is CPU-bound by design, so shared-host load slows the
    # control PC too; only a slowdown twice the control's is receiver-local.
    control_ok = (
        ratio is not None and control_ratio is not None and ratio <= 0.5 * control_ratio
    )
    ok = ratio is not None and ratio <= 0.50 and control_ok
    return ok, build_verify_result(
        failure,
        ok,
        {
            "host": params.host_name,
            "large_url": url,
            "baseline_throughput_bps": baseline,
            "injected_throughput_bps": bps,
            "injected_time_s": seconds,
            "throughput_ratio": ratio,
            "downloads": samples,
            "control_host": failure._control_host(params),
            "control_throughput_ratio": control_ratio,
            "control_ok": control_ok,
        },
    )


def receiver_contention(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The starved receiver slows bulk TCP delivery while the path stays clean.

    Requires goodput to fall against the healthy reading and a receiver-side
    bottleneck signal: window closure, delayed ACKs, or read stalls.
    """
    if failure.net_env.RECEIVER_PROBE == "download":
        return _receiver_download(failure, params)
    base = getattr(failure, "_audit_receiver_baseline", None)
    if not base or not base.get("median_bps"):
        return False, {"error": "no_healthy_baseline"}
    runtime = failure.runtime
    streams, acks, stalls = _receiver_streams(
        runtime, base["sender"], base["receiver_ip"]
    )
    if not all(s["ok"] for s in streams):
        return False, {
            "error": "stream_failed",
            "streams": streams,
            "delayed_acks": acks,
            "receiver_stall_share": stalls,
        }
    bps = median_float([s["bps"] or 0.0 for s in streams])
    ratio = bps / base["median_bps"] if bps is not None else None
    rwnd_share = median_rwnd_share(streams)
    # A path-loss gate needs a sample where one lost probe under shared-host
    # load stays below it (1 of 10 is 10%; 1 of 40 is 2.5%).
    ping = ping_stats(
        runtime, base["sender"], base["receiver_ip"], count=40, interval_sec=0.2
    )
    control_ok = ping.loss_percent is not None and ping.loss_percent <= MAX_LOSS_PERCENT
    throughput_degraded = ratio is not None and ratio <= RECEIVER_MAX_THROUGHPUT_RATIO
    base_rwnd = float(base.get("rwnd_limited_share") or 0.0)
    window_limited = rwnd_share is not None and rwnd_share >= max(
        RECEIVER_MIN_RWND_SHARE, min(_RWND_SHARE_CAP, base_rwnd + _RWND_SHARE_MARGIN)
    )
    baseline_delta = base.get("delayed_acks", {}).get("delta")
    ack_increase = (
        baseline_delta is not None
        and baseline_delta <= _HEALTHY_DELAYED_ACKS_MAX
        and acks["delta"] is not None
        and acks["delta"] - baseline_delta >= _RECEIVER_MIN_EXTRA_DELAYED_ACKS
    )
    # On paths with naturally frequent delayed ACKs, look for the sink
    # missing its own read deadlines throughout the transfer.
    baseline_stalls = base.get("receiver_stall_share")
    receiver_stalled = (
        baseline_stalls is not None
        and baseline_stalls <= _HEALTHY_STALL_SHARE_MAX
        and stalls is not None
        and stalls >= _RECEIVER_MIN_STALL_SHARE
    )
    verified = (
        control_ok
        and throughput_degraded
        and (window_limited or ack_increase or receiver_stalled)
    )
    return verified, build_verify_result(
        failure,
        verified,
        {
            "host": params.host_name,
            "baseline": base,
            "delayed_acks": acks,
            "receiver_stall_share": stalls,
            "streams": streams,
            "median_bps": bps,
            "throughput_ratio": ratio,
            "throughput_degraded": throughput_degraded,
            "rwnd_limited_share": rwnd_share,
            "ping_loss_percent": ping.loss_percent,
            "ping_rtt_ms": ping.rtt_avg_ms,
            "control_ok": control_ok,
        },
    )
