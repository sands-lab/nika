"""Compare pre- and post-injection probe snapshots against symptom expectations."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

SymptomExpectation = Literal[
    "reachable",
    "unreachable",
    "loss_increased",
    "latency_increased",
    "degraded",
    "gray_loss",
    "control_plane_down",
    "isolation",
    "none",
]

_Measurement = float | str | None
_Signals = Mapping[str, _Measurement]


def _loss_increased(before: _Measurement, after: _Measurement, minimum: float) -> bool:
    if before is None or after is None:
        return False
    current, baseline = float(after), float(before)
    return current >= minimum and current > baseline


def _degradation(
    before: _Signals, after: _Signals, loss_min_percent: float, latency_factor: float
) -> tuple[bool, dict[str, object]]:
    before_ms, after_ms = before.get("http_time_ms"), after.get("http_time_ms")
    before_rtt, after_rtt = before.get("rtt_avg_ms"), after.get("rtt_avg_ms")
    before_bps, after_bps = before.get("bits_per_second"), after.get("bits_per_second")
    before_loss, after_loss = before.get("loss_percent"), after.get("loss_percent")
    # HTTP needs a strict increase. RTT also accepts the exact factor.
    signals = {
        "http_broke": before.get("http_ok") is True and after.get("http_ok") is False,
        "slower_http": before_ms is not None
        and after_ms is not None
        and float(after_ms) > float(before_ms) * latency_factor,
        "slower_rtt": before_rtt is not None
        and after_rtt is not None
        and float(after_rtt) >= float(before_rtt) * latency_factor,
        # A service already above the absolute threshold must degrade further.
        "absolute_slow": before_ms is not None
        and float(before_ms) < 500.0
        and after_ms is not None
        and float(after_ms) >= 500.0,
        "throughput_drop": before_bps is not None
        and after_bps is not None
        and 0 < float(after_bps) < float(before_bps) * 0.5,
        "loss_degraded": _loss_increased(before_loss, after_loss, loss_min_percent),
    }
    return any(signals.values()), {
        **signals,
        "before_ms": before_ms,
        "after_ms": after_ms,
        "before_rtt": before_rtt,
        "after_rtt": after_rtt,
        "before_bps": before_bps,
        "after_bps": after_bps,
        "before_loss": before_loss,
        "after_loss": after_loss,
    }


def _unreachable(before: _Signals, after: _Signals) -> tuple[bool, dict[str, object]]:
    # A signal must have been healthy before injection and measured afterwards.
    ping_broke = before.get("ping_ok") is True and after.get("ping_ok") is False
    http_broke = before.get("http_ok") is True and after.get("http_ok") is False
    mtu_failed = any(
        before.get(key) is False and after.get(key) is True
        for key in ("mtu_blackhole", "mtu_frag_needed")
    )
    return ping_broke or http_broke or mtu_failed, {
        "ping_broke": ping_broke,
        "http_broke": http_broke,
        "mtu_blackhole": after.get("mtu_blackhole"),
        "mtu_frag_needed": after.get("mtu_frag_needed"),
    }


def compare_symptom(
    before: dict[str, Any],
    after: dict[str, Any],
    expect: SymptomExpectation,
    *,
    loss_min_percent: float = 10.0,
    latency_factor: float = 2.0,
) -> tuple[bool, dict[str, Any]]:
    """Compare baseline vs post-inject probe snapshots for behavioral tests."""
    details: dict[str, Any] = {"expect": expect, "before": before, "after": after}
    if expect == "none":
        return True, details
    if expect == "reachable":
        ok = bool(after.get("ping_ok") or after.get("http_ok"))
        observed = ok
    elif expect == "unreachable":
        ok, observed = _unreachable(before, after)
    elif expect == "degraded":
        ok, observed = _degradation(before, after, loss_min_percent, latency_factor)
    elif expect in {"loss_increased", "gray_loss"}:
        baseline, current = before.get("loss_percent"), after.get("loss_percent")
        if expect == "gray_loss":
            ok = (
                baseline is not None
                and current is not None
                and float(baseline) < 0.5
                and 0.5 <= float(current) <= 15.0
            )
        else:
            before_loss, after_loss = float(baseline or 0.0), float(current or 0.0)
            ok = (
                baseline is not None
                and current is not None
                and _loss_increased(before_loss, after_loss, loss_min_percent)
            )
            baseline, current = before_loss, after_loss
        observed = {"before_loss": baseline, "after_loss": current}
    elif expect == "latency_increased":
        before_ms, after_ms = before.get("rtt_avg_ms"), after.get("rtt_avg_ms")
        if before_ms is None or after_ms is None:
            before_ms, after_ms = before.get("http_time_ms"), after.get("http_time_ms")
        ok = (
            before_ms is not None
            and after_ms is not None
            and float(after_ms) >= float(before_ms) * latency_factor
        )
        observed = {"before_ms": before_ms, "after_ms": after_ms}
    elif expect == "control_plane_down":
        observed = after.get("control_plane_ok")
        ok = before.get("control_plane_ok") is True and observed is False
    elif expect == "isolation":
        broken = before.get("symptom_ok") is True and after.get("symptom_ok") is False
        intact = after.get("control_ok") is True
        ok = broken and intact
        observed = {"symptom_broken": broken, "control_intact": intact}
    else:
        return False, details
    details["observed"] = observed
    return ok, details
