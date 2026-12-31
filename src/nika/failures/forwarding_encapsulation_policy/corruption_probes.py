"""Forwarding corruption and per-flow blackhole symptom probes (test-path only)."""

from __future__ import annotations

import base64
import ipaddress
import re
import time
from typing import Any

from nika.failures.rca.inventory import iter_link_termination_points, parse_endpoint
from nika.failures.support.addressing import lab_addresses
from nika.failures.support.data_plane_probes import (
    egress_device,
    probe_ends,
    run_iperf,
)
from nika.probes.exec import exec_or_empty
from nika.probes.network import ping_stats
from nika.probes.results import build_verify_result
from nika.runtime.base import LabRuntime
from nika.runtime.spec import NodeRole
from nika.validation.symptom.probe import resolve_probe_path

# Short timed TCP transfers over many fresh connections, so many five-tuples
# cross the device whatever subset of flows it corrupts. A timed test also ends
# when a flow stalls on a segment the device corrupts on every retransmission.
FLOW_ROUNDS = 2
FLOWS_PER_ROUND = 16
ROUND_SECONDS = 2
CSUM_ERRORS_MIN = 5

# Fresh TCP connections per reading; each gets a new ephemeral port and so a
# new five-tuple. Connections whose SYN the device drops time out.
CONNECT_ATTEMPTS = 48
CONNECT_TIMEOUT_SEC = 2
CONNECT_FAILURES_MIN = 2
# Echo loss above this means the path is down, not a per-flow black hole.
CONNECT_ECHO_LOSS_MAX = 10.0
_LISTEN_PORT = 15241
_LISTENER = (
    "import socket\n"
    "s = socket.socket()\n"
    "s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
    f"s.bind(('', {_LISTEN_PORT}))\n"
    "s.listen(256)\n"
    "while True:\n"
    "    s.accept()[0].close()\n"
)
_LISTENER_B64 = base64.b64encode(_LISTENER.encode()).decode()


def _tcp_csum_errors(runtime: LabRuntime, host: str) -> int | None:
    """``InCsumErrors`` from the host's ``Tcp:`` counters in /proc/net/snmp."""
    rows = [
        line.split()
        for line in exec_or_empty(runtime, host, "cat /proc/net/snmp").splitlines()
        if line.startswith("Tcp:")
    ]
    if len(rows) != 2 or "InCsumErrors" not in rows[0]:
        return None
    return int(rows[1][rows[0].index("InCsumErrors")])


def _forwarding_reading(failure: Any, ends: dict[str, Any]) -> dict[str, Any]:
    """Checksum failures the two end hosts count during fresh TCP transfers."""
    runtime = failure.runtime
    hosts = (ends["src"], ends["dst_host"])
    start = {host: _tcp_csum_errors(runtime, host) for host in hosts}
    transfers = [
        run_iperf(
            runtime,
            ends,
            port=15231 + index,
            args=f"-t {ROUND_SECONDS} -P {FLOWS_PER_ROUND}{' -R' if reverse else ''}",
            seconds=ROUND_SECONDS,
        )
        for index, reverse in enumerate((False, True) * FLOW_ROUNDS)
    ]
    end = {host: _tcp_csum_errors(runtime, host) for host in hosts}
    deltas = [
        after - before
        for host in hosts
        if (before := start[host]) is not None and (after := end[host]) is not None
    ]
    return {
        "tcp_csum_errors": sum(deltas) if len(deltas) == len(hosts) else None,
        "retransmits": sum(t.get("retransmits") or 0 for t in transfers),
        "flows": len(transfers) * FLOWS_PER_ROUND,
        "transfer_errors": [t["error"] for t in transfers if t.get("error")],
    }


def _crossing_ends(failure: Any, params: Any) -> dict[str, Any]:
    """End hosts whose traffic leaves the forwarding device through ``intf_name``.

    For Linux-routed paths, check the kernel egress and confirm the router
    appears in the sender's traceroute. Switches and routers that forward
    outside the Linux routing table use the scenario's declared path.
    """
    from nika.failures.rca.inventory import interfaces_for_node, kernel_data_interface

    runtime = failure.runtime
    device, intf = params.forwarding_device, params.intf_name
    addresses = lab_addresses(runtime)
    ends = probe_ends(failure, params, addresses)
    identity = failure.net_env.machine_identities.get(device)
    if getattr(identity, "role", None) is not NodeRole.ROUTER:
        return ends
    topology_ports = set(interfaces_for_node(failure.net_env, device))
    kernel_ports = {
        kernel_data_interface(failure.net_env, device, name) for name in topology_ports
    }
    inject_dev = kernel_data_interface(failure.net_env, device, intf)

    def egresses(ip: str) -> bool:
        return egress_device(runtime, device, ip) == inject_dev

    device_ips = {
        str(ipaddress.ip_interface(address).ip)
        for _i, address in addresses.get(device, ())
    }

    def crosses(sender: str, ip: str) -> bool:
        trace = exec_or_empty(
            runtime, sender, f"traceroute -n -q 1 -w 1 -m 8 {ip}", timeout=20
        )
        return bool(
            device_ips.intersection(re.findall(r"^\s*\d+\s+([\d.]+)", trace, re.M))
        )

    if "error" not in ends:
        scenario_route = egress_device(runtime, device, ends["dst"])
        if scenario_route not in kernel_ports and {
            "srl",
            "iosxr",
            "routeros",
        }.intersection(identity.capabilities):
            return ends
        # With ECMP upstream, a sender may reach the destination around this device.
        if scenario_route == inject_dev and crosses(ends["src"], ends["dst"]):
            return ends
    hosts = [
        node
        for node in addresses
        if getattr(failure.net_env.machine_identities.get(node), "role", None)
        in {NodeRole.HOST, NodeRole.SERVICE}
        and addresses[node]
    ]
    receivers = [
        (node, str(ipaddress.ip_interface(addresses[node][0][1]).ip)) for node in hosts
    ]
    receivers = [(node, ip) for node, ip in receivers if egresses(ip)]
    # Prefer the reverse of the scenario path: the scenario's own sender is
    # known to reach its destination, and its destination reaches it back.
    receivers.sort(key=lambda item: item[0] != ends.get("src"))
    receivers = receivers[:3]
    senders = list(dict.fromkeys([ends.get("dst_host"), ends.get("src"), *hosts]))
    for receiver, ip in receivers:
        for sender in [s for s in senders if s and s != receiver][:12]:
            if crosses(sender, ip):
                return {"src": sender, "dst": ip, "dst_host": receiver}
    return {**ends, "error": "no_end_host_path_leaves_the_device_port"}


def forwarding_corruption_baseline(
    failure: Any, params: Any
) -> tuple[bool, dict[str, Any]]:
    ends = _crossing_ends(failure, params)
    if "error" in ends:
        return False, ends
    reading = _forwarding_reading(failure, ends)
    failure._audit_forwarding = {"ends": ends, "before": reading}
    ok = reading["tcp_csum_errors"] == 0 and not reading["transfer_errors"]
    return ok, {**ends, **reading}


def evaluate_device_forwarding_corruption_symptom(
    failure: Any,
    params: Any,
) -> tuple[bool, dict[str, Any]]:
    """End hosts receive TCP segments that fail their checksum."""
    state = getattr(failure, "_audit_forwarding", None) or {}
    if not state:
        return False, {"error": "no_baseline_reading"}
    after = _forwarding_reading(failure, state["ends"])
    errors = after["tcp_csum_errors"]
    verified = (
        state["before"]["tcp_csum_errors"] == 0
        and errors is not None
        and errors >= CSUM_ERRORS_MIN
    )
    return verified, build_verify_result(
        failure, verified, {**state["ends"], "before": state["before"], "after": after}
    )


def _connect_reading(failure: Any, ends: dict[str, Any]) -> dict[str, Any]:
    """Failed fresh TCP connects from ``src`` to ``dst``, and echo loss on the same pair."""
    runtime = failure.runtime
    pid = exec_or_empty(
        runtime,
        ends["dst_host"],
        f'nohup python3 -c "$(echo {_LISTENER_B64} | base64 -d)" '
        ">/dev/null 2>&1 & echo $!",
    ).split()
    try:
        ready = False
        deadline = time.monotonic() + 5
        while pid and pid[-1].isdigit() and time.monotonic() < deadline:
            sockets = exec_or_empty(
                runtime,
                ends["dst_host"],
                f"ss -Hltnp 'sport = :{_LISTEN_PORT}'",
            )
            if f"pid={pid[-1]}," in sockets:
                ready = True
                break
            time.sleep(0.1)
        if not ready:
            return {
                "attempts": 0,
                "failed": 0,
                "echo_loss_percent": None,
                "error": "listener_not_ready",
            }
        out = exec_or_empty(
            runtime,
            ends["src"],
            f"for i in $(seq {CONNECT_ATTEMPTS}); do "
            f"timeout {CONNECT_TIMEOUT_SEC} bash -c "
            f"'</dev/tcp/{ends['dst']}/{_LISTEN_PORT}' 2>/dev/null "
            "&& echo ok || echo fail; done",
            timeout=CONNECT_ATTEMPTS * (CONNECT_TIMEOUT_SEC + 1) + 10,
        )
    finally:
        if pid and pid[-1].isdigit():
            exec_or_empty(runtime, ends["dst_host"], f"kill {pid[-1]} 2>/dev/null")
    echo = ping_stats(runtime, ends["src"], ends["dst"], count=20, interval_sec=0.2)
    results = out.split()
    return {
        "attempts": len(results),
        "failed": results.count("fail"),
        "echo_loss_percent": echo.loss_percent,
    }


def _facing_ends(failure: Any, params: Any) -> dict[str, Any]:
    """Send to the end host behind ``intf_name``, so every flow to it crosses the port.

    Falls back to ``_crossing_ends`` when the port does not face an end host.
    """
    device, intf = params.forwarding_device, params.intf_name
    peer = None
    for _key, tps in iter_link_termination_points(failure.net_env):
        ends = [parse_endpoint(str(tp)) for tp in tps]
        if len(ends) == 2 and (device, intf) in ends:
            peer = next(end for end in ends if end != (device, intf))
    identity = failure.net_env.machine_identities.get(peer[0]) if peer else None
    if peer is None or getattr(identity, "role", None) not in {
        NodeRole.HOST,
        NodeRole.SERVICE,
    }:
        return _crossing_ends(failure, params)
    addresses = dict(lab_addresses(failure.runtime).get(peer[0], []))
    path = resolve_probe_path(
        failure.scenario_name,
        params,
        topo_size=getattr(failure.net_env, "topo_size", None) or "s",
    )
    src = path.src_host if path is not None else None
    if peer[1] not in addresses or not src or src == peer[0]:
        return _crossing_ends(failure, params)
    dst = str(ipaddress.ip_interface(addresses[peer[1]]).ip)
    return {"src": src, "dst": dst, "dst_host": peer[0]}


def flow_blackhole_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    ends = _facing_ends(failure, params)
    if "error" in ends:
        return False, ends
    reading = _connect_reading(failure, ends)
    failure._audit_flow_blackhole = {"ends": ends, "before": reading}
    ok = reading["attempts"] == CONNECT_ATTEMPTS and reading["failed"] == 0
    return ok, {**ends, **reading}


def flow_blackhole(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Some fresh TCP connections across the device fail while echo still passes."""
    state = getattr(failure, "_audit_flow_blackhole", None) or {}
    if not state:
        return False, {"error": "no_baseline_reading"}
    after = _connect_reading(failure, state["ends"])
    loss = after["echo_loss_percent"]
    verified = (
        after["attempts"] == CONNECT_ATTEMPTS
        and CONNECT_FAILURES_MIN <= after["failed"] < CONNECT_ATTEMPTS
        and loss is not None
        and loss <= CONNECT_ECHO_LOSS_MAX
    )
    return verified, build_verify_result(
        failure, verified, {**state["ends"], "before": state["before"], "after": after}
    )
