"""Custom evaluate_symptom handlers for failures with domain-specific gates."""

from __future__ import annotations

import time
from typing import Any

from nika.failures.base import CustomProbes
from nika.probes.exec import primary_ipv4
from nika.probes.network import parse_ping_stats, ping_stats
from nika.probes.results import build_verify_result

# Receive loss of the realtime call on the remark target's path must reach
# this level (and rise this far over the healthy reading) to count as degraded.
_RTP_LOSS_PERCENT = 10.0
_RTP_LOSS_DELTA = 8.0
_RTP_INTERVALS = 3
_RTP_BASELINE_ATTEMPTS = 3
_RTP_HEALTHY_LOSS_PERCENT = 5.0
_RTP_WAIT_SEC = 50.0


def _rtp_quality(failure: Any, params: Any) -> dict[str, Any]:
    """Call statistics the receiving softphone logs for the sender's stream.

    Reads only intervals that start after the probe does. The scenario's own
    call carries the traffic, so the probe adds no load of its own.
    """
    from nika.net_env.enterprise_branch.workload import MEDIA_LOG
    from nika.traffic.apps.media_peer import parse_stats

    runtime = failure.runtime
    src_ip = primary_ipv4(runtime, params.src_host)
    start = runtime.exec(params.dst_host, "date -u +%Y-%m-%dT%H:%M:%SZ").strip()
    deadline = time.monotonic() + _RTP_WAIT_SEC
    fresh: list[dict[str, Any]] = []
    while True:
        out = runtime.exec(params.dst_host, f"tail -n 200 {MEDIA_LOG} 2>/dev/null")
        rows = [parse_stats(line) for line in out.splitlines()]
        fresh = [
            r for r in rows if r and r["source"] == src_ip and str(r["time"]) > start
        ]
        if len(fresh) >= _RTP_INTERVALS or time.monotonic() > deadline:
            break
        time.sleep(5.0)
    rx = sum(int(r["rx"]) for r in fresh)
    lost = sum(int(r["lost"]) for r in fresh)
    return {
        "src_ip": src_ip,
        "intervals": fresh,
        "loss_percent": 100.0 * lost / (rx + lost) if rx + lost else None,
        "max_jitter_ms": max((float(r["jitter"]) for r in fresh), default=None),
        "error": None if fresh else "no_call_statistics",
    }


def vrf_dscp_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Healthy receive loss of the call on the remark target's path.

    Host saturation can spike one reading, so it is re-measured while the
    pooled loss stays above ``_RTP_HEALTHY_LOSS_PERCENT``; a reading that
    never settles marks the baseline unreliable.
    """
    attempts: list[dict[str, Any]] = []
    for _ in range(_RTP_BASELINE_ATTEMPTS):
        sample = _rtp_quality(failure, params)
        attempts.append(sample)
        loss = sample["loss_percent"]
        if isinstance(loss, float) and loss <= _RTP_HEALTHY_LOSS_PERCENT:
            break
    loss = attempts[-1]["loss_percent"]
    reliable = isinstance(loss, float) and loss <= _RTP_HEALTHY_LOSS_PERCENT
    failure._audit_rtp_baseline = loss
    failure._audit_rtp_sham = None
    return reliable, {
        **attempts[-1],
        "baseline_reliable": reliable,
        "attempt_loss_percent": [a["loss_percent"] for a in attempts],
        **({} if reliable else {"error": "healthy_baseline_unreliable"}),
    }


def vrf_dscp_remarking(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Demoted media competes with bulk in best effort and loses packets.

    The healthy reference is the lower of the baseline and the sham reading
    (the first read after the baseline, before inject), so one noisy healthy
    measurement cannot hide the delta.
    """
    base = getattr(failure, "_audit_rtp_baseline", None)
    if not isinstance(base, float):
        return False, {"error": "no_healthy_rtp_baseline"}
    sham = getattr(failure, "_audit_rtp_sham", None)
    current = _rtp_quality(failure, params)
    loss = current["loss_percent"]
    if sham is None and isinstance(loss, float):
        failure._audit_rtp_sham = loss
    reference = base if sham is None else min(base, sham)
    verified = (
        isinstance(loss, float)
        and loss >= _RTP_LOSS_PERCENT
        and loss - reference >= _RTP_LOSS_DELTA
    )
    return verified, build_verify_result(
        failure,
        verified,
        {
            "baseline_loss_percent": base,
            "sham_loss_percent": sham,
            "reference_loss_percent": reference,
            "current": current,
        },
    )


def _overlay_ef_sample(failure: Any, params: Any, media_probe) -> tuple[bool, dict]:
    before = {q: failure.queue_state(params, q) for q in ("ef", "be")}
    media_ok, media = media_probe(failure, params)
    target = primary_ipv4(failure.runtime, params.dst_host)
    ping = (
        ping_stats(failure.runtime, params.src_host, target, count=5, interval_sec=0.2)
        if target
        else parse_ping_stats("", count=5)
    )
    after = {q: failure.queue_state(params, q) for q in ("ef", "be")}
    delta = {
        q: {k: after[q][k] - before[q][k] for k in ("bytes", "packets", "drops")}
        for q in before
    }
    control_ok = (
        ping.loss_percent == 0
        and delta["be"]["bytes"] > 0
        and delta["be"]["drops"] == 0
    )
    return media_ok and control_ok, {
        "media": media,
        "before": before,
        "after": after,
        "delta": delta,
        "ping_loss_percent": ping.loss_percent,
        "ping_rtt_ms": ping.rtt_avg_ms,
        "control_ok": control_ok,
    }


def overlay_ef_baseline(failure: Any, params: Any) -> tuple[bool, dict]:
    # Recovery can drain a standing FIFO during the first media reading.
    # Require a fresh window with healthy media and no further queue drops.
    attempts = []
    ok = False
    sample: dict[str, Any] = {}
    for _ in range(3):
        ok, sample = _overlay_ef_sample(failure, params, vrf_dscp_baseline)
        ok = (
            ok
            and sample["delta"]["ef"]["packets"] > 0
            and sample["delta"]["ef"]["drops"] == 0
        )
        attempts.append(
            {
                "media_loss_percent": sample["media"]["loss_percent"],
                "ef_drops": sample["delta"]["ef"]["drops"],
                "control_ok": sample["control_ok"],
            }
        )
        if ok:
            break
    sample["attempts"] = attempts
    failure._audit_overlay_baseline = sample
    return ok, sample


def overlay_ef_undersized(failure: Any, params: Any) -> tuple[bool, dict]:
    # At CHR rates the existing FIFO can hold over 30 seconds of media.
    # Receive sequence gaps appear after those already queued packets leave.
    attempts = []
    ok = False
    sample: dict[str, Any] = {}
    for _ in range(3):
        ok, sample = _overlay_ef_sample(failure, params, vrf_dscp_remarking)
        attempts.append(sample)
        ok = (
            ok
            and sample["delta"]["ef"]["drops"] > 0
            and sample["delta"]["ef"]["packets"] > 0
        )
        if ok:
            break
    return ok, build_verify_result(
        failure,
        ok,
        {
            "baseline": getattr(failure, "_audit_overlay_baseline", None),
            "attempts": attempts,
            **sample,
        },
    )


def get_custom_probes(failure: str) -> CustomProbes | None:
    """Load the probe pair declared by this registered failure ID."""
    from nika.failures.registry import get_failure_class

    cls = get_failure_class(failure)
    if cls is None or cls.symptom_probe != "custom":
        return None
    return cls.custom_probes()


def evaluate_custom_baseline(
    failure: str, instance: Any, params: Any
) -> tuple[bool, dict[str, Any]] | None:
    """Return the healthy pre-inject reading, or ``None`` without a baseline."""
    probes = get_custom_probes(failure)
    return None if probes is None else probes.baseline(instance, params)


def evaluate_custom_symptom(
    failure: str, instance: Any, params: Any
) -> tuple[bool, dict[str, Any]]:
    probes = get_custom_probes(failure)
    if probes is None:
        return False, {"error": f"no_custom_handler:{failure}"}
    return probes.symptom(instance, params)
