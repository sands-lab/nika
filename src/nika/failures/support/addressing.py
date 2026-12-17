"""Stateless host-addressing and baseline reachability helpers (cross-domain)."""

from __future__ import annotations

import ipaddress
import json
import re
import shlex
import time
from collections.abc import Callable
from typing import Any

from nika.failures.support import audit_state
from nika.failures.support.routing_state import HOST_PREFIXES
from nika.probes.exec import exec_or_empty
from nika.probes.network import ping_stats
from nika.probes.results import build_verify_result
from nika.runtime.base import LabRuntime

ECHO_COUNT = 10
# Healthy-baseline reads: a healthy path may shed an occasional echo (the
# enterprise WAN loses about 1 in 3000 under host scheduling noise), so a
# lossy read is repeated before the path is called unhealthy. A freshly
# deployed lab under host load can also lose a path for about a minute while
# routing settles, so the reads span roughly 70 s.
HEALTHY_READS = 6
HEALTHY_READ_GAP_SEC = 5.0
_MGMT_PREFIXES = ("127.", "172.100.", "172.101.", "172.20.", "172.18.")
_MGMT_IFACES = {"mgmt0", "eth0"}


def _valid_ipv4(text: str) -> str:
    try:
        parsed = ipaddress.ip_address(text)
    except ValueError:
        return ""
    return text if parsed.version == 4 else ""


def iface_ipv4(runtime: LabRuntime, node: str, iface: str) -> str:
    """IPv4 address configured on ``iface``, or empty if that port has none."""
    quoted = shlex.quote(iface)
    out = exec_or_empty(
        runtime,
        node,
        f"ip -4 -o addr show dev {quoted} scope global | awk '{{print $4}}'",
    )
    cidr = next((line.strip() for line in out.splitlines() if line.strip()), "")
    return _valid_ipv4(cidr.split("/")[0])


def eth0_ip(runtime: LabRuntime, node: str) -> str:
    return iface_ipv4(runtime, node, "eth0")


def _probe_ips(runtime: LabRuntime, node: str) -> list[str]:
    """Data-plane IPv4 addresses on ``node``, loopbacks included, management omitted."""
    found: list[str] = []
    seen: set[str] = set()

    def add(ip: str) -> None:
        ip = _valid_ipv4(ip)
        if ip and ip not in seen and not ip.startswith(_MGMT_PREFIXES):
            seen.add(ip)
            found.append(ip)

    getter = getattr(runtime, "get_data_plane_host_ip", None)
    if callable(getter):
        add(str(getter(node, with_prefix=False) or ""))
    output = exec_or_empty(runtime, node, "ip -j -4 addr")
    try:
        links = json.loads(output) if output.lstrip().startswith("[") else []
    except json.JSONDecodeError:
        links = []
    if not isinstance(links, list):
        links = []
    for link in links:
        if not isinstance(link, dict):
            continue
        name = str(link.get("ifname") or "").split("@", 1)[0]
        if name in _MGMT_IFACES:
            continue
        for addr in link.get("addr_info") or []:
            if not isinstance(addr, dict) or addr.get("family") not in ("inet", 2):
                continue
            add(str(addr.get("local") or ""))
    add(eth0_ip(runtime, node))
    return found


def lab_addresses(runtime: LabRuntime) -> dict[str, list[tuple[str, str]]]:
    """Global IPv4 ``(interface, address/prefix)`` pairs of every lab node."""
    found: dict[str, list[tuple[str, str]]] = {}
    for node in sorted(runtime.list_nodes()):
        output = exec_or_empty(runtime, node, "ip -4 -o addr show scope global")
        found[node] = re.findall(r"^\d+:\s+(\S+)\s+inet\s+(\S+)", output, re.M)
    return found


def healthy_read[T](
    read: Callable[[], T], loss_percent: Callable[[T], float]
) -> tuple[T, int]:
    """Repeat a healthy-baseline read until it has no loss; return it and the read count.

    A path that stays lossy fails every read, so only transient loss is absorbed.
    Fault-time predicates must not use this.
    """
    attempt = 1
    while True:
        result = read()
        if loss_percent(result) == 0.0 or attempt >= HEALTHY_READS:
            return result, attempt
        time.sleep(HEALTHY_READ_GAP_SEC)
        attempt += 1


def reachable(runtime: LabRuntime, src: str, ip: str) -> bool:
    """The address is live and routed from ``src``: at least one of 3 echoes answers."""
    return ping_stats(runtime, src, ip, count=3, interval_sec=0.2).loss_percent < 100.0


def echo_loss(runtime: LabRuntime, src: str, ip: str) -> float:
    return ping_stats(runtime, src, ip, count=ECHO_COUNT, interval_sec=0.2).loss_percent


def healthy_loss(runtime: LabRuntime, src: str, ip: str) -> float:
    loss, _reads = healthy_read(
        lambda: echo_loss(runtime, src, ip), lambda value: value
    )
    return loss


def _observers(runtime: LabRuntime, target_ip: str, exclude: set[str]) -> dict:
    """Pick a host that reaches ``target_ip`` and one more host as control."""
    nodes = [node for node in sorted(runtime.list_nodes()) if node not in exclude]
    candidates = [node for node in nodes if node.startswith(HOST_PREFIXES)] or nodes
    others = [node for node in nodes if node not in candidates]
    observer = next(
        (
            node
            for node in candidates[:12] + others[:12]
            if reachable(runtime, node, target_ip)
        ),
        None,
    )
    if observer is None:
        return {}
    for node in candidates + [node for node in nodes if node not in candidates]:
        if node == observer:
            continue
        for ip in _probe_ips(runtime, node):
            if ip != target_ip and reachable(runtime, observer, ip):
                return {"observer": observer, "control_ip": ip, "target_ip": target_ip}
    gateway = runtime.get_default_gateway(observer)
    if gateway and gateway != target_ip and reachable(runtime, observer, gateway):
        return {"observer": observer, "control_ip": gateway, "target_ip": target_ip}
    return {}


def address_baseline(
    failure: Any, host: str, intf: str = "eth0"
) -> tuple[bool, dict[str, Any]]:
    """A peer reaches ``host`` at its assigned address, and a control host."""
    runtime = failure.runtime
    target_ip = (runtime.get_host_ip(host, intf, with_prefix=True) or "").split("/")[0]
    ends = _observers(runtime, target_ip, {host}) if target_ip else {}
    if not ends:
        return False, {"error": "no_peer_reaches_target", "target_host": host}
    ends = {**ends, "target_host": host}
    audit_state(failure)["address_ends"] = ends
    target_loss = healthy_loss(runtime, ends["observer"], ends["target_ip"])
    control_loss = healthy_loss(runtime, ends["observer"], ends["control_ip"])
    ok = target_loss == 0.0 and control_loss == 0.0
    return ok, {
        **ends,
        "target_loss_percent": target_loss,
        "control_loss_percent": control_loss,
    }


def address_unreachable(failure: Any, label: str) -> tuple[bool, dict[str, Any]]:
    """Echoes from the peer to the assigned address are lost; the control's are not."""
    ends = audit_state(failure).get("address_ends") or {}
    if not ends:
        return False, {"error": "no_baseline_observer"}
    runtime = failure.runtime
    target_loss = echo_loss(runtime, ends["observer"], ends["target_ip"])
    control_loss = echo_loss(runtime, ends["observer"], ends["control_ip"])
    control_ok = control_loss == 0.0
    verified = target_loss == 100.0 and control_ok
    return verified, build_verify_result(
        failure,
        verified,
        {
            **ends,
            "target": label,
            "echoes": ECHO_COUNT,
            "target_loss_percent": target_loss,
            "control_loss_percent": control_loss,
            "control_ok": control_ok,
        },
    )
