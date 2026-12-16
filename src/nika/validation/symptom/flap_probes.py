"""Periodic link-flap symptom probes (test-path only).

A fast echo train across the link shows the flap as alternating runs of lost
and answered echoes. A healthy link answers every echo; a dead link answers
none.
"""

from __future__ import annotations

import re
import shlex
import time
from typing import Any

from nika.net_env.base import ProbePath
from nika.net_env.verify import exec_or_empty, ping_stats
from nika.problems.base import build_verify_result
from nika.problems.link_interface.link import (
    fabric_echo_command,
    fabric_echo_patterns,
    fabric_flap_paths,
)
from nika.problems.rca.inventory import (
    iter_link_termination_points,
    kernel_data_interface,
    parse_endpoint,
    resolve_default_intf,
)
from nika.problems.support.oracle import is_ip_node
from nika.runtime.base import LabRuntime
from nika.validation.symptom.addressing_probes import iface_ipv4
from nika.validation.symptom.path_probes import echo
from nika.validation.symptom.probe import _resolve_path

BASELINE_PING_COUNT = 15
BASELINE_MAX_LOSS_PERCENT = 5.0
# 15 s of echoes every 100 ms spans several 1 s down / 1 s up cycles.
TRAIN_COUNT = 150
TRAIN_INTERVAL_SEC = 0.1
# A run shorter than this many echoes is jitter, not a link state.
MIN_RUN = 3
# Echoes held in the sender's queue while the carrier is down return late;
# healthy paths, WAN delay included, answer well within this bound.
LATE_REPLY_MS = 500.0
MIN_CYCLES = 3


def assert_baseline_healthy(
    runtime: LabRuntime,
    path: ProbePath,
) -> tuple[bool, dict[str, Any]]:
    """Require a healthy path before injecting a link fault."""
    if not path.dst_ip:
        return False, {"error": "no_probe_dst"}
    last_details: dict[str, Any] = {"error": "no_probe_attempt"}
    for attempt in range(3):
        stats = ping_stats(
            runtime,
            path.src_host,
            path.dst_ip,
            count=BASELINE_PING_COUNT,
            interval_sec=0.2,
        )
        last_details = {
            "src_host": path.src_host,
            "dst_ip": path.dst_ip,
            "loss_percent": stats.loss_percent,
            "received": stats.received,
            "transmitted": stats.transmitted,
            "attempt": attempt + 1,
        }
        if stats.received > 0 and stats.loss_percent <= BASELINE_MAX_LOSS_PERCENT:
            return True, last_details
        if attempt < 2:
            time.sleep(2.0)
    return False, last_details


def _direct_peer_probe(problem: Any, params: Any) -> tuple[str, str] | None:
    """Return the outgoing interface and an on-link peer's IPv4 address."""
    env = problem.net_env
    host = params.host_name
    if not is_ip_node(env, host):
        return None
    intf = resolve_default_intf(params.intf_name, env, host)
    interface = kernel_data_interface(env, host, intf)
    endpoint = f"{host}:{intf}"
    for _link, members in iter_link_termination_points(env):
        if endpoint not in members:
            continue
        for member in members:
            peer, port = parse_endpoint(member)
            if peer == host or not port:
                continue
            addr = iface_ipv4(
                problem.runtime, peer, kernel_data_interface(env, peer, port)
            )
            if addr:
                route = exec_or_empty(
                    problem.runtime,
                    host,
                    f"ip -4 route get {addr} oif {shlex.quote(interface)}",
                )
                if route.split()[:3] == [addr, "dev", interface]:
                    return interface, addr
    return None


def _echo_train(
    runtime: LabRuntime,
    src: str,
    dst: str,
    *,
    count: int = TRAIN_COUNT,
    separate_pings: bool = False,
    interface: str | None = None,
) -> dict[str, Any]:
    """Answered (``!``) and lost (``.``) echoes in send order, and their runs."""
    deadline = round(count * TRAIN_INTERVAL_SEC) + 2
    if separate_pings or interface:
        bind = f" -I {shlex.quote(interface)}" if interface else ""
        # A long-lived ping socket can stop after an interface reports a local
        # unreachable error. Reopen it for each sample while keeping one exec.
        command = (
            f"end=$(($(date +%s)+{deadline})); "
            'while [ "$(date +%s)" -lt "$end" ]; do '
            f"if ping -n -c 1 -W 0.2{bind} {shlex.quote(dst)} >/dev/null 2>&1; "
            "then printf '!'; else printf '.'; fi; sleep 0.1; done"
        )
        output = exec_or_empty(runtime, src, command, timeout=deadline + 15.0)
        if not output or any(char not in "!." for char in output):
            return {"src": src, "dst": dst, "error": output[:300] or "no_ping_samples"}
        pattern = output
    else:
        output = exec_or_empty(
            runtime,
            src,
            f"ping -n -c {count} -i {TRAIN_INTERVAL_SEC} -W 1 -w {deadline} {dst}",
            timeout=deadline + 15.0,
        )
        sent_match = re.search(r"(\d+) packets transmitted", output)
        if sent_match is None or output.startswith("[TIMEOUT]"):
            return {"src": src, "dst": dst, "error": output[:300] or "no_ping_summary"}
        sent = int(sent_match.group(1))
        # Only echo replies carry a TTL; ICMP unreachables do not. A late
        # reply was queued through an outage, so it counts as lost.
        answered = {
            int(seq)
            for seq, rtt in re.findall(r"icmp_seq=(\d+) ttl=\d+ time=([\d.]+)", output)
            if float(rtt) <= LATE_REPLY_MS
        }
        pattern = "".join("!" if seq in answered else "." for seq in range(1, sent + 1))
    return _train_stats(src, dst, pattern)


def _train_stats(src, dst, pattern):
    sent = len(pattern)
    runs = [match.group(0) for match in re.finditer(r"!+|\.+", pattern)]
    return {
        "src": src,
        "dst": dst,
        "sent": sent,
        "pattern": pattern,
        "loss_percent": round(100.0 * pattern.count(".") / sent, 1) if sent else 100.0,
        "down_runs": sum(1 for run in runs if run[0] == "." and len(run) >= MIN_RUN),
        "up_runs": sum(1 for run in runs if run[0] == "!" and len(run) >= MIN_RUN),
    }


def _fabric_trains(runtime, src, destinations, count):
    output = exec_or_empty(
        runtime,
        src,
        fabric_echo_command(destinations, count),
        timeout=count * TRAIN_INTERVAL_SEC + 15,
    )
    patterns = fabric_echo_patterns(output)
    return [_train_stats(src, dst, patterns.get(dst, "")) for dst in destinations]


def _periodic_loss(train):
    return (
        train["loss_percent"] <= 80.0
        and train["down_runs"] >= MIN_CYCLES
        and train["up_runs"] >= MIN_CYCLES
    )


def flap_baseline(problem: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Every echo of the train is answered on the healthy path."""
    fabric = fabric_flap_paths(problem.net_env, params.host_name, params.intf_name)
    if fabric:
        trains = _fabric_trains(problem.runtime, *fabric, TRAIN_COUNT)
        problem._audit_flap_before = {"flows": trains}
        return bool(trains) and all(
            t["sent"] == TRAIN_COUNT and t["loss_percent"] <= 1.0 for t in trains
        ), problem._audit_flap_before
    if (connected := _direct_peer_probe(problem, params)) is not None:
        interface, dst = connected
        train = _echo_train(problem.runtime, params.host_name, dst, interface=interface)
        train["interface"] = interface
    else:
        topo_size = getattr(problem.net_env, "topo_size", None) or "s"
        path = _resolve_path(
            problem.scenario_name, params, topo_size=topo_size, net_env=problem.net_env
        )
        if path is None or not path.dst_ip:
            return False, {"error": "no_probe_path"}
        train = _echo_train(problem.runtime, path.src_host, path.dst_ip)
        if "error" not in train:
            train["ttls"] = echo(problem.runtime, path.src_host, path.dst_ip)["ttls"]
    if "error" in train:
        return False, train
    problem._audit_flap_before = train
    return train["loss_percent"] <= 1.0, train


def evaluate_link_flap_symptom(
    problem: Any,
    params: Any,
) -> tuple[bool, dict[str, Any]]:
    """Echo loss comes in repeated outages separated by recoveries."""
    before = getattr(problem, "_audit_flap_before", None)
    if not before:
        return False, {"error": "no_baseline_train"}
    # Include four complete flap cycles regardless of probe start phase.
    count = max(
        TRAIN_COUNT,
        round(
            (MIN_CYCLES + 1) * (params.down_time + params.up_time) / TRAIN_INTERVAL_SEC
        ),
    )
    if "flows" in before:
        flows = before["flows"]
        trains = _fabric_trains(
            problem.runtime, flows[0]["src"], [t["dst"] for t in flows], count
        )
        verified = any(t["sent"] == count and _periodic_loss(t) for t in trains)
        return verified, build_verify_result(
            problem.root_cause_name,
            verified,
            {"before": before, "after": {"flows": trains}},
        )
    train = _echo_train(
        problem.runtime,
        before["src"],
        before["dst"],
        count=count,
        separate_pings=problem.lab_backend == "containerlab",
        interface=before.get("interface"),
    )
    if "error" in train:
        return False, {"error": "flap_probe_failed", "after": train}
    # The flap shows as repeated bursts of consecutive lost echoes between
    # answered runs. A router that reroutes around the down port cuts each
    # burst short, so the share of lost echoes has no floor beyond them.
    periodic_loss = _periodic_loss(train)
    # A 1 s / 1 s flap on a meshed IGP link drops the adjacency and the
    # probe sticks to a longer detour, so later cycles are not lost.
    after_ttls = (
        []
        if before.get("interface")
        else echo(problem.runtime, before["src"], before["dst"])["ttls"]
    )
    before_ttls = before.get("ttls") or []
    rerouted = (
        bool(before_ttls)
        and bool(after_ttls)
        and max(after_ttls) < min(before_ttls)
        and train["down_runs"] >= 1
    )
    verified = periodic_loss or rerouted
    return verified, build_verify_result(
        fault_type=problem.root_cause_name,
        verified=verified,
        details={
            "before": before,
            "after": {**train, "ttls": after_ttls},
            "comparison": {
                "periodic_loss": periodic_loss,
                "rerouted": rerouted,
            },
        },
    )
