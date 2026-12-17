"""Link-layer corruption and capacity bottleneck symptom probes (test-path only)."""

from __future__ import annotations

import time
from typing import Any

from nika.failures.support.addressing import healthy_read
from nika.failures.support.data_plane_probes import (
    IPERF_SECONDS,
    egress_device,
    goodput,
    probe_ends,
)
from nika.failures.support.path_probes import (
    declared_probe,
    direct_peer_probe,
    link_end_host,
    link_probe_path,
)
from nika.net_env.base import ProbePath
from nika.probes.exec import exec_or_empty
from nika.probes.network import ping_stats, start_iperf3_server, stop_iperf3_server
from nika.probes.results import build_verify_result
from nika.runtime.base import LabRuntime

# Echo train for frame loss: 300 echoes every 30 ms.
ECHO_COUNT = 300
ECHO_INTERVAL_SEC = 0.03
LOSS_MIN_PERCENT = 2.0
THROUGHPUT_MAX_RATIO = 0.5
# Healthy-path echo loss the baseline tolerates.
_HEALTHY_ECHO_LOSS_MAX = 0.5
CAPACITY_MAX_RATIO = 0.1

_RX_BYTES = (
    'for i in /sys/class/net/*; do [ "${i##*/}" = lo ] || '
    "cat $i/statistics/rx_bytes; done"
)


def _link_corruption_reading(failure: Any, ends: dict[str, Any]) -> dict[str, Any]:
    runtime = failure.runtime
    echo = ping_stats(
        runtime,
        ends["src"],
        ends["dst"],
        count=ECHO_COUNT,
        interval_sec=ECHO_INTERVAL_SEC,
    )
    return {
        "echo_loss_percent": echo.loss_percent,
        "echo_received": echo.received,
        "tcp": goodput(runtime, ends, port=15221),
    }


def _data_flows_back(failure: Any, params: Any, ends: dict[str, Any]) -> bool:
    """Whether data must flow from ``dst`` to ``src`` to leave the corrupted port.

    Corruption acts on the target interface's egress. When the target's route
    to the destination leaves through another interface (or the target owns
    the destination), the probe data must flow back toward the observer.
    Without a Linux route lookup on the target, only ownership decides.
    """
    egress = egress_device(failure.runtime, params.host_name, ends["dst"])
    if egress is None:
        return ends["dst_host"] == params.host_name
    route_interface = egress
    if route_interface == params.intf_name:
        return False
    master = (
        exec_or_empty(
            failure.runtime,
            params.host_name,
            f"readlink /sys/class/net/{params.intf_name}/master",
        )
        .strip()
        .rsplit("/", 1)[-1]
    )
    return route_interface != master


def _corrupted_link_path(failure: Any, params: Any) -> ProbePath | None:
    """A path across the corrupted link.

    Between two routers it runs from one end to the other where both hold
    Linux addresses, since traffic elsewhere may take a redundant link.
    """
    if not declared_probe(params) and link_end_host(failure, params) is None:
        peer = direct_peer_probe(failure, params)
        if peer is not None:
            return ProbePath(src_host=params.host_name, dst_ip=peer[1])
    return link_probe_path(failure, params)


def link_corruption_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    ends = probe_ends(failure, params, path=_corrupted_link_path(failure, params))
    if "error" in ends:
        return False, ends
    ends["reverse"] = _data_flows_back(failure, params, ends)
    # A busy host can drop a few healthy echoes; re-read before judging the path.
    reading, _reads = healthy_read(
        lambda: _link_corruption_reading(failure, ends),
        lambda r: 0.0 if r["echo_loss_percent"] <= _HEALTHY_ECHO_LOSS_MAX else 1.0,
    )
    # Host load can only lower a goodput sample, so the higher of two healthy
    # samples is the path's rate.
    second = goodput(failure.runtime, ends, port=15221)
    if (second.get("received_bps") or 0) > (reading["tcp"].get("received_bps") or 0):
        reading = {**reading, "tcp": second}
    failure._audit_corruption = {"ends": ends, "before": reading}
    ok = reading["echo_loss_percent"] <= _HEALTHY_ECHO_LOSS_MAX and bool(
        reading["tcp"]["received_bps"]
    )
    return ok, {**ends, **reading}


def evaluate_link_corruption_symptom(
    failure: Any, params: Any
) -> tuple[bool, dict[str, Any]]:
    """Corrupted frames are dropped: echoes are lost and TCP goodput collapses."""
    state = getattr(failure, "_audit_corruption", None) or {}
    if not state:
        return False, {"error": "no_baseline_reading"}
    before = state["before"]
    after = _link_corruption_reading(failure, state["ends"])
    before_bps = before["tcp"]["received_bps"]
    after_bps = after["tcp"]["received_bps"]
    frame_loss = (
        after["echo_received"] > 0
        and after["echo_loss_percent"] >= LOSS_MIN_PERCENT
        and before["echo_loss_percent"] <= _HEALTHY_ECHO_LOSS_MAX
    )
    goodput_drop = bool(before_bps) and (
        after_bps is None or float(after_bps) < float(before_bps) * THROUGHPUT_MAX_RATIO
    )
    verified = frame_loss and goodput_drop
    return verified, build_verify_result(
        failure,
        verified,
        {
            **state["ends"],
            "before": before,
            "after": after,
            "comparison": {"frame_loss": frame_loss, "goodput_drop": goodput_drop},
        },
    )


def _rx_bytes(runtime: LabRuntime, host: str) -> int | None:
    values = exec_or_empty(runtime, host, _RX_BYTES).split()
    return (
        sum(int(v) for v in values)
        if values and all(v.isdigit() for v in values)
        else None
    )


def _delivered_rate(runtime: LabRuntime, ends: dict[str, Any]) -> dict[str, Any]:
    """Bytes per second the receiver takes in while ``src`` sends TCP for 5 s.

    The receiver's interface counters are read around the transfer, so the
    reading does not depend on iperf3 exchanging results, which a deep queue
    at a bottleneck can hold back for minutes.
    """
    pid = start_iperf3_server(runtime, ends["dst_host"], 15201)
    try:
        start = _rx_bytes(runtime, ends["dst_host"])
        clock = time.monotonic()
        exec_or_empty(
            runtime,
            ends["src"],
            f"timeout {IPERF_SECONDS + 3} iperf3 -c {ends['dst']} -p 15201 "
            f"-t {IPERF_SECONDS} >/dev/null 2>&1",
            timeout=IPERF_SECONDS + 15,
        )
        end = _rx_bytes(runtime, ends["dst_host"])
        elapsed = time.monotonic() - clock
    finally:
        stop_iperf3_server(runtime, ends["dst_host"], pid)
    if start is None or end is None:
        return {"error": "no_rx_counters", "received_bps": None}
    return {
        "received_bytes": end - start,
        "seconds": round(elapsed, 1),
        "received_bps": (end - start) * 8 / elapsed,
    }


def capacity_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    ends = probe_ends(failure, params)
    if "error" in ends:
        return False, ends
    reading = _delivered_rate(failure.runtime, ends)
    failure._audit_capacity = {"ends": ends, "before": reading}
    return bool(reading["received_bps"]), {**ends, **reading}


def evaluate_link_capacity_symptom(
    failure: Any,
    params: Any,
) -> tuple[bool, dict[str, Any]]:
    """The receiver takes in far less than on the healthy link, but traffic flows."""
    state = getattr(failure, "_audit_capacity", None) or {}
    if not state:
        return False, {"error": "no_baseline_reading"}
    before_bps = state["before"]["received_bps"]
    after = _delivered_rate(failure.runtime, state["ends"])
    after_bps = after["received_bps"]
    verified = (
        bool(before_bps)
        and bool(after_bps)
        and float(after_bps) < float(before_bps) * CAPACITY_MAX_RATIO
    )
    return verified, build_verify_result(
        failure, verified, {**state["ends"], "before": state["before"], "after": after}
    )
