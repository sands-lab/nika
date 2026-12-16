"""Symptom probes for corruption and capacity link faults (test-path only).

The baseline chooses the probe path on the healthy lab, measures the same
metrics the symptom reads, and keeps both on the failure.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import re
import time
from typing import Any

from nika.failures.rca.inventory import iter_link_termination_points, parse_endpoint
from nika.net_env.base import ProbePath
from nika.probes.exec import exec_or_empty
from nika.probes.network import (
    ping_stats,
    start_iperf3_server,
    stop_iperf3_server,
)
from nika.probes.results import build_verify_result
from nika.runtime.base import LabRuntime
from nika.runtime.spec import NodeRole
from nika.validation.symptom.addressing_probes import healthy_read, lab_addresses
from nika.validation.symptom.path_probes import (
    declared_probe,
    direct_peer_probe,
    link_end_host,
    link_probe_path,
)
from nika.validation.symptom.probe import resolve_probe_path

# Echo train for frame loss: 300 echoes every 30 ms.
ECHO_COUNT = 300
ECHO_INTERVAL_SEC = 0.03
LOSS_MIN_PERCENT = 2.0
IPERF_SECONDS = 5
THROUGHPUT_MAX_RATIO = 0.5
# Healthy-path echo loss the baseline tolerates.
_HEALTHY_ECHO_LOSS_MAX = 0.5
CAPACITY_MAX_RATIO = 0.1
# Short timed TCP transfers over many fresh connections, so many five-tuples
# cross the device whatever subset of flows it corrupts. A timed test also ends
# when a flow stalls on a segment the device corrupts on every retransmission.
FLOW_ROUNDS = 2
FLOWS_PER_ROUND = 16
ROUND_SECONDS = 2
CSUM_ERRORS_MIN = 5


def _ends(
    failure: Any,
    params: Any,
    addresses: dict[str, list[tuple[str, str]]] | None = None,
    path: ProbePath | None = None,
) -> dict[str, Any]:
    """The path across the fault and the host that owns its destination.

    Without ``path``, the scenario path for the fault's parameters.
    """
    if path is None:
        path = resolve_probe_path(
            failure.scenario_name,
            params,
            topo_size=getattr(failure.net_env, "topo_size", None) or "s",
            net_env=failure.net_env,
        )
    if path is None or not path.dst_ip:
        return {"error": "no_probe_path"}
    if addresses is None:
        addresses = lab_addresses(failure.runtime)
    dst_ip = ipaddress.ip_address(path.dst_ip)
    owner = next(
        (
            node
            for node, rows in addresses.items()
            if any(ipaddress.ip_interface(addr).ip == dst_ip for _i, addr in rows)
        ),
        None,
    )
    if owner is None:
        return _host_behind(failure, path.src_host, path.dst_ip, addresses)
    return {"src": path.src_host, "dst": path.dst_ip, "dst_host": owner}


def _host_behind(
    failure: Any, src: str, router_ip: str, addresses: dict[str, list[tuple[str, str]]]
) -> dict[str, Any]:
    """An end host that ``src`` reaches through the router address ``router_ip``.

    A native router (XRd, RouterOS) keeps its addresses outside Linux and runs
    no iperf3, so the probe measures toward a host whose traceroute from
    ``src`` passes that address, crossing the same link.
    """
    runtime = failure.runtime
    hosts = [
        node
        for node in addresses
        if node != src
        and addresses[node]
        and getattr(failure.net_env.machine_identities.get(node), "role", None)
        in {NodeRole.HOST, NodeRole.SERVICE}
    ]
    for host in hosts[:12]:
        ip = str(ipaddress.ip_interface(addresses[host][0][1]).ip)
        trace = exec_or_empty(
            runtime, src, f"traceroute -n -q 1 -w 1 -m 8 {ip}", timeout=20
        )
        if router_ip in re.findall(r"\b\d+\.\d+\.\d+\.\d+\b", trace):
            return {"src": src, "dst": ip, "dst_host": host, "via": router_ip}
    return {"error": "no_end_host_behind_the_probe_destination", "dst": router_ip}


def _iperf(
    runtime: LabRuntime,
    ends: dict[str, Any],
    *,
    port: int,
    args: str,
    seconds: int,
) -> dict[str, Any]:
    """Run one iperf3 test from ``src`` to ``dst_host`` and read both ends."""
    pid = start_iperf3_server(runtime, ends["dst_host"], port)
    try:
        raw = exec_or_empty(
            runtime,
            ends["src"],
            f"timeout {seconds + 20} iperf3 -c {ends['dst']} -p {port} {args} -J",
            timeout=seconds + 30,
        )
    finally:
        stop_iperf3_server(runtime, ends["dst_host"], pid)
    try:
        data = json.loads(raw[raw.index("{") :])
    except ValueError:
        return {"error": "no_iperf_result", "raw": raw[-300:]}
    end = data.get("end") or {}
    received = end.get("sum_received") or {}
    sent = end.get("sum_sent") or {}
    return {
        "error": data.get("error"),
        "received_bps": received.get("bits_per_second"),
        "received_bytes": received.get("bytes"),
        "retransmits": sent.get("retransmits"),
    }


def _goodput(runtime: LabRuntime, ends: dict[str, Any], port: int) -> dict[str, Any]:
    """Receiver-side TCP goodput from ``src`` toward ``dst``.

    With ``ends["reverse"]`` the data flows from ``dst`` back to ``src``.
    """
    args = f"-t {IPERF_SECONDS}" + (" -R" if ends.get("reverse") else "")
    return _iperf(runtime, ends, port=port, args=args, seconds=15)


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
        "tcp": _goodput(runtime, ends, port=15221),
    }


def _data_flows_back(failure: Any, params: Any, ends: dict[str, Any]) -> bool:
    """Whether data must flow from ``dst`` to ``src`` to leave the corrupted port.

    Corruption acts on the target interface's egress. When the target's route
    to the destination leaves through another interface (or the target owns
    the destination), the probe data must flow back toward the observer.
    Without a Linux route lookup on the target, only ownership decides.
    """
    egress = _egress_device(failure.runtime, params.host_name, ends["dst"])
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


def _egress_device(runtime: LabRuntime, host: str, ip: str) -> str | None:
    """The physical interface that carries the host's packets toward ``ip``.

    A route through a tunnel (WireGuard, GRE, IPIP, VXLAN) leaves through the
    interface that reaches the tunnel's remote endpoint, so the lookup follows
    the endpoint to the underlay. A route that resolves to a VRF master is
    looked up again in that VRF to find the member port.
    """
    device = None
    for _hop in range(3):
        route = exec_or_empty(runtime, host, f"ip -4 route get {ip}")
        match = re.search(r"\bdev (\S+)", route)
        if match is None:
            return device
        device = match.group(1)
        link = exec_or_empty(runtime, host, f"ip -d link show dev {device}")
        if re.search(r"^\s+vrf table\b", link, re.M):
            # A VRF master stands for its member port: resolve it in the VRF table.
            member = re.search(
                r"\bdev (\S+)",
                exec_or_empty(runtime, host, f"ip -4 route get {ip} vrf {device}"),
            )
            if member is None:
                return device
            device = member.group(1)
            link = exec_or_empty(runtime, host, f"ip -d link show dev {device}")
        if re.search(r"^\s+wireguard\b", link, re.M):
            endpoints = exec_or_empty(runtime, host, f"wg show {device} endpoints")
            remote = re.search(r"\s(\d+\.\d+\.\d+\.\d+):\d+", endpoints)
        else:
            remote = re.search(r"\bremote (\d+\.\d+\.\d+\.\d+)", link)
        if remote is None:
            return device
        ip = remote.group(1)
    return device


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
    ends = _ends(failure, params, path=_corrupted_link_path(failure, params))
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
    second = _goodput(failure.runtime, ends, port=15221)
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
        _iperf(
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
    ends = _ends(failure, params, addresses)
    identity = failure.net_env.machine_identities.get(device)
    if getattr(identity, "role", None) is not NodeRole.ROUTER:
        return ends
    topology_ports = set(interfaces_for_node(failure.net_env, device))
    kernel_ports = {
        kernel_data_interface(failure.net_env, device, name) for name in topology_ports
    }
    inject_dev = kernel_data_interface(failure.net_env, device, intf)

    def egresses(ip: str) -> bool:
        return _egress_device(runtime, device, ip) == inject_dev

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
        scenario_route = _egress_device(runtime, device, ends["dst"])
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


_RX_BYTES = (
    'for i in /sys/class/net/*; do [ "${i##*/}" = lo ] || '
    "cat $i/statistics/rx_bytes; done"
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
    ends = _ends(failure, params)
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
