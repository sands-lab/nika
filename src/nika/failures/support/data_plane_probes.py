"""Stateless data-plane endpoint, egress, and iperf helpers (cross-domain)."""

from __future__ import annotations

import ipaddress
import json
import re
from typing import Any

from nika.failures.support.addressing import lab_addresses
from nika.net_env.base import ProbePath
from nika.probes.exec import exec_or_empty
from nika.probes.network import start_iperf3_server, stop_iperf3_server
from nika.runtime.base import LabRuntime
from nika.runtime.spec import NodeRole
from nika.validation.symptom.probe import resolve_probe_path

IPERF_SECONDS = 5


def probe_ends(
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
    """An end host that ``src`` reaches through the router address ``router_ip``."""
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


def run_iperf(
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


def goodput(runtime: LabRuntime, ends: dict[str, Any], port: int) -> dict[str, Any]:
    """Receiver-side TCP goodput from ``src`` toward ``dst``.

    With ``ends["reverse"]`` the data flows from ``dst`` back to ``src``.
    """
    args = f"-t {IPERF_SECONDS}" + (" -R" if ends.get("reverse") else "")
    return run_iperf(runtime, ends, port=port, args=args, seconds=15)


def egress_device(runtime: LabRuntime, host: str, ip: str) -> str | None:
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
