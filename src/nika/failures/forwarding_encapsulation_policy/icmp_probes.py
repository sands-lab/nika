"""ICMP Fragmentation Needed filtering probe (test-path only).

A host behind the filtering node receives ICMP Destination Unreachable
messages sent across that node. Code 4 (Fragmentation Needed) is the probe
signal; code 3 (Port Unreachable) on the same path is the control.
"""

from __future__ import annotations

import shlex
from typing import Any

from nika.failures.rca.inventory import kernel_data_interface
from nika.failures.support.addressing import iface_ipv4
from nika.failures.support.benchmark_targets import attached_end_hosts
from nika.failures.support.routing_state import HOST_PREFIXES
from nika.probes.network import ping_stats
from nika.probes.results import build_verify_result
from nika.runtime.base import LabRuntime

_COUNT = 5

# Sends ``count`` ICMP type 3 messages with ``code`` that quote a TCP packet
# from the receiver, as a router on a smaller-MTU hop would.
_SENDER = r"""
import socket, struct, sys
dst, code, count = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
def checksum(data):
    if len(data) % 2:
        data += b"\0"
    total = sum(struct.unpack("!%dH" % (len(data) // 2), data))
    total = (total >> 16) + (total & 0xFFFF)
    return ~(total + (total >> 16)) & 0xFFFF
src = socket.inet_aton(sys.argv[4])
inner = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 1500, 1, 0x4000, 64, 6, 0,
                    socket.inet_aton(dst), src) + struct.pack("!HHI", 40000, 80, 1)
sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
for _ in range(count):
    head = struct.pack("!BBHHH", 3, code, 0, 0, 1280)
    packet = head + inner
    packet = packet[:2] + struct.pack("!H", checksum(packet)) + packet[4:]
    sock.sendto(packet, (dst, 0))
"""


def _data_ipv4(failure: Any, node: str) -> str:
    """IPv4 on ``node``'s first topology data interface (never management)."""
    return iface_ipv4(
        failure.runtime, node, kernel_data_interface(failure.net_env, node)
    )


def _endpoints(failure: Any, node: str) -> dict[str, str]:
    """Pick a host attached to ``node`` and a remote host that reaches it."""
    runtime = failure.runtime
    neighbors = runtime.get_connected_devices(node)
    receiver = next(iter(attached_end_hosts(failure.net_env, node)), None)
    if receiver is None:
        raise RuntimeError(f"no end host is attached to {node}")
    receiver_ip = _data_ipv4(failure, receiver)
    capture_iface = kernel_data_interface(failure.net_env, receiver)
    if not receiver_ip:
        raise RuntimeError(f"no data-plane address on {receiver}:{capture_iface}")
    for sender in sorted(runtime.list_nodes()):
        if (
            sender in neighbors
            or sender == node
            or not sender.startswith(HOST_PREFIXES)
        ):
            continue
        stats = ping_stats(runtime, sender, receiver_ip, count=2, interval_sec=0.2)
        if stats.loss_percent == 0.0:
            sender_ip = _data_ipv4(failure, sender)
            if not sender_ip:
                continue
            return {
                "sender": sender,
                "sender_ip": sender_ip,
                "receiver": receiver,
                "receiver_ip": receiver_ip,
                "capture_iface": capture_iface,
            }
    raise RuntimeError(f"no remote host reaches {receiver} across {node}")


def _delivered(runtime: LabRuntime, ends: dict[str, str]) -> dict[str, int]:
    """Count code 4 and code 3 messages that reach the receiver."""
    capture = "/tmp/probe-icmp.pcap"
    iface = shlex.quote(ends["capture_iface"])
    runtime.exec(
        ends["receiver"],
        f"rm -f {capture}; (timeout 8 tcpdump -ni {iface} -w {capture} "
        "'icmp[0] == 3' >/dev/null 2>&1 &)",
    )
    runtime.exec(ends["receiver"], "sleep 1")
    for code in (4, 3):
        runtime.exec(
            ends["sender"],
            f"python3 -c {shlex.quote(_SENDER)} {ends['receiver_ip']} {code} {_COUNT} "
            f"{ends['sender_ip']}",
            timeout=15,
        )
    runtime.exec(ends["receiver"], "sleep 8")
    counts = {}
    for code in (4, 3):
        out = runtime.exec(
            ends["receiver"],
            f"tcpdump -nr {capture} 'icmp[0] == 3 and icmp[1] == {code}' "
            "2>/dev/null | wc -l",
        )
        counts[f"code{code}"] = int((out.strip().splitlines() or ["0"])[-1])
    return counts


def frag_needed_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    ends = _endpoints(failure, params.host_name)
    failure._audit_icmp_ends = ends
    counts = _delivered(failure.runtime, ends)
    ok = counts["code4"] >= _COUNT and counts["code3"] >= _COUNT
    return ok, {**ends, "sent_per_code": _COUNT, **counts}


def frag_needed_filtered(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Fragmentation Needed no longer crosses the node; other ICMP still does."""
    ends = getattr(failure, "_audit_icmp_ends", None)
    if not ends or "capture_iface" not in ends:
        ends = _endpoints(failure, params.host_name)
    counts = _delivered(failure.runtime, ends)
    control_ok = counts["code3"] >= _COUNT
    verified = counts["code4"] == 0 and control_ok
    return verified, build_verify_result(
        failure,
        verified,
        {**ends, "sent_per_code": _COUNT, **counts, "control_ok": control_ok},
    )
