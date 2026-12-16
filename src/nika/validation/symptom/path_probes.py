"""Path symptom probes for link, static-route, and MTU faults (test-path only).

The baseline chooses the probe endpoints on the healthy lab and keeps them on
the failure, so the sham, symptom, and later reads measure the same path.
"""

from __future__ import annotations

import ipaddress
import re
import shlex
import time
from dataclasses import replace
from typing import Any

from nika.failures.rca.inventory import (
    iter_link_termination_points,
    kernel_data_interface,
    link_peer,
    parse_endpoint,
    resolve_default_intf,
)
from nika.failures.support.oracle import is_ip_node
from nika.net_env.base import ProbePath
from nika.probes.exec import exec_or_empty
from nika.probes.results import build_verify_result
from nika.probes.routing import srl_bgp_established_peers
from nika.runtime.base import LabRuntime
from nika.runtime.shared.execution import is_timeout_output
from nika.runtime.spec import NodeRole
from nika.validation.symptom.addressing_probes import (
    _HOST_PREFIXES,
    address_baseline,
    address_unreachable,
    healthy_read,
    iface_ipv4,
    lab_addresses,
)
from nika.validation.symptom.probe import _is_endpoint_host, resolve_probe_path

ECHO_COUNT = 10
LINK_READS = 3
LINK_READ_GAP_SEC = 5.0
# Echo payloads: one that fits a 1500-byte MTU with room to spare, the
# largest that fits, and a small one that fits any MTU.
_LARGE_PAYLOAD = 1400
_MAX_PAYLOAD = 1472
_SMALL_PAYLOAD = 64


def echo(
    runtime: LabRuntime,
    src: str,
    dst: str,
    *,
    count: int = ECHO_COUNT,
    interval_sec: float = 0.2,
    size: int | None = None,
    df: bool = False,
    interface: str | None = None,
) -> dict[str, Any]:
    """Send ``count`` echoes and return the replies with their TTLs."""
    size_arg = f" -s {size}" if size is not None else ""
    bind = f" -I {shlex.quote(interface)}" if interface else ""
    df_arg = " -M do" if df else ""
    output = exec_or_empty(
        runtime,
        src,
        f"ping -n -c {count} -i {interval_sec} -W 2{size_arg}{df_arg}{bind} {dst}",
        timeout=count * interval_sec + 10.0,
    )
    replies = dict(re.findall(r"(?:icmp_)?seq=(\d+) ttl=(\d+)", output))
    received = len(replies)
    result = {
        "src": src,
        "dst": dst,
        "sent": count,
        "received": received,
        "loss_percent": round(100.0 * (count - received) / count, 1),
        "ttls": sorted({int(ttl) for ttl in replies.values()}),
        # A ping that never ran or was cut off says nothing about the path.
        "measured": bool(output.strip()) and not is_timeout_output(output),
    }
    if interface:
        result["interface"] = interface
        result["transmitted"] = bool(
            re.search(rf"^{count} packets transmitted", output, re.M)
        )
    return result


def _is_end_host(failure: Any, node: str) -> bool:
    identity = failure.net_env.machine_identities.get(node)
    if identity is not None:
        # Infrastructure servers, such as a public web server or an RPKI
        # validator, are endpoints too: they terminate traffic, not forward it.
        return identity.role in {
            NodeRole.HOST,
            NodeRole.SERVICE,
            NodeRole.INFRASTRUCTURE,
        }
    return _is_endpoint_host(node)


def _topo_size(failure: Any) -> str:
    return getattr(failure.net_env, "topo_size", None) or "s"


def declared_probe(params: Any) -> bool:
    """Whether the fault names its own probe source."""
    return bool(
        getattr(params, "observer_device", None)
        or getattr(params, "symptom_host", None)
    )


def link_end_host(failure: Any, params: Any) -> str | None:
    """The end host on either side of the faulted link."""
    if _is_end_host(failure, params.host_name):
        return params.host_name
    intf = resolve_default_intf(params.intf_name, failure.net_env, params.host_name)
    endpoint = f"{params.host_name}:{intf}"
    for _link, members in iter_link_termination_points(failure.net_env):
        if len(members) == 2 and endpoint in members:
            nodes = {parse_endpoint(str(member))[0] for member in members}
            (peer,) = nodes - {params.host_name} or {None}
            return peer if peer and _is_end_host(failure, peer) else None
    return None


def link_probe_path(failure: Any, params: Any) -> ProbePath | None:
    """The scenario path, taken from the end host on the faulted link if it has one.

    Every path of an end host crosses its one data link, whichever side of the
    link the fault names. A probe source declared with the fault is kept.
    """
    path = resolve_probe_path(
        failure.scenario_name,
        params,
        topo_size=_topo_size(failure),
        net_env=failure.net_env,
    )
    if path is None or declared_probe(params):
        return path
    host = link_end_host(failure, params)
    if host is None or host == path.dst_host:
        return path
    return replace(path, src_host=host)


def direct_peer_probe(failure: Any, params: Any) -> tuple[str, str] | None:
    """Return the outgoing interface and an on-link peer's IPv4 address."""
    env = failure.net_env
    host = params.host_name
    if not is_ip_node(env, host):
        return None
    intf = resolve_default_intf(params.intf_name, env, host)
    interface = kernel_data_interface(env, host, intf)
    # A bridge port has no address: replies go to the bridge, not to the port.
    if not iface_ipv4(failure.runtime, host, interface):
        return None
    endpoint = f"{host}:{intf}"
    for _link, members in iter_link_termination_points(env):
        if endpoint not in members:
            continue
        for member in members:
            peer, port = parse_endpoint(member)
            if peer == host or not port:
                continue
            addr = iface_ipv4(
                failure.runtime, peer, kernel_data_interface(env, peer, port)
            )
            if addr:
                route = exec_or_empty(
                    failure.runtime,
                    host,
                    f"ip -4 route get {addr} oif {shlex.quote(interface)}",
                )
                if route.split()[:3] == [addr, "dev", interface]:
                    return interface, addr
    return None


def link_path_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Echo replies across the link before inject.

    An end host's attachment is observed from a peer that pings the host's
    address. Any other link is observed on a path across it and, where both
    ends hold addresses, between its two ends: a redundant link can fail
    without changing any end-to-end path.
    """
    host = params.host_name
    if _is_end_host(failure, host):
        intf = resolve_default_intf(params.intf_name, failure.net_env, host)
        failure._audit_link_path = {"mode": "end_host"}
        ok, evidence = address_baseline(failure, host, intf)
        return ok, {"mode": "end_host", **evidence}
    path = link_probe_path(failure, params)
    before = None
    if path is not None and path.echo_ip:
        before = _clean_echo(failure.runtime, path.src_host, path.echo_ip)
    adjacent = None
    if (peer := direct_peer_probe(failure, params)) is not None:
        interface, address = peer
        adjacent = {
            **_clean_echo(failure.runtime, host, address, interface=interface),
            "interface": interface,
        }
    if before is None and adjacent is None:
        return False, {"error": "no_probe_path"}
    # Only a path that was healthy before the fault can show its loss.
    healthy = {
        name: read
        for name, read in (("before", before), ("adjacent", adjacent))
        if read and read["loss_percent"] == 0.0
    }
    failure._audit_link_path = {"mode": "transit", **healthy}
    return bool(healthy), {
        "mode": "transit",
        **(before or {}),
        "adjacent": adjacent,
    }


def _path_change(runtime: LabRuntime, before: dict[str, Any]) -> dict[str, Any]:
    """Whether the path measured by ``before`` is now cut or longer.

    The routing protocol may still be converging right after inject; a partial
    read is retried until the path settles.
    """
    reads = 0
    while True:
        after = echo(
            runtime, before["src"], before["dst"], interface=before.get("interface")
        )
        reads += 1
        # A bound echo also proves that ping sent its packets.
        cut = (
            after["measured"]
            and after["received"] == 0
            and after.get("transmitted", True)
        )
        rerouted = (
            after["received"] == after["sent"]
            and bool(before["ttls"])
            and max(after["ttls"]) < min(before["ttls"])
        )
        settled = cut or rerouted or after["ttls"] == before["ttls"]
        if settled or reads == LINK_READS:
            return {
                "after": after,
                "reads": reads,
                "path_cut": cut,
                "rerouted": rerouted,
            }
        time.sleep(LINK_READ_GAP_SEC)


def link_detach_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Echo replies across a detached link from its intact peer, bound to its data port.

    A surviving ECMP path can have the same hop count, so a numbered transit
    attachment is probed from the peer directly. End hosts and other links use
    :func:`link_path_baseline`.
    """

    host = params.host_name
    intf = resolve_default_intf(params.intf_name, failure.net_env, host)
    peer = link_peer(failure.net_env, host, intf)
    if (
        not _is_end_host(failure, host)
        and peer
        and all(is_ip_node(failure.net_env, node) for node in (host, peer[0]))
        and (dst := _link_ipv4(failure, host, intf))
        and _link_ipv4(failure, *peer)
    ):
        interface = kernel_data_interface(failure.net_env, *peer)
        before = echo(failure.runtime, peer[0], dst, interface=interface)
        failure._audit_link_path = {"mode": "transit", "before": before}
        return before["transmitted"] and before["loss_percent"] == 0, {
            "mode": "transit",
            **before,
        }
    return link_path_baseline(failure, params)


def link_path_lost(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Traffic no longer crosses the link.

    On a transit link the path is either cut (every echo lost) or the routing
    protocol moves it to a longer detour, so every reply arrives with a lower
    TTL than any reply on the healthy path. When the path shows neither, the
    two ends of the link no longer reach each other over it.
    """
    state = getattr(failure, "_audit_link_path", None) or {}
    if state.get("mode") == "end_host":
        return address_unreachable(failure, "attached_host")
    before, adjacent = state.get("before"), state.get("adjacent")
    if not before and not adjacent:
        return False, {"error": "no_baseline_path"}
    details: dict[str, Any] = {"mode": "transit", "before": before}
    verified = False
    if before:
        details |= _path_change(failure.runtime, before)
        verified = details["path_cut"] or details["rerouted"]
    if adjacent and not verified:
        ends = echo(
            failure.runtime,
            adjacent["src"],
            adjacent["dst"],
            interface=adjacent["interface"],
        )
        # A ping that could not send says nothing about the link.
        verified = ends["measured"] and ends["transmitted"] and ends["received"] == 0
        details |= {"adjacent": ends, "ends_cut": verified}
    return verified, build_verify_result(failure, verified, details)


def largest_reply_packet(runtime: LabRuntime, src: str, dst: str) -> int | None:
    """Largest IP packet in which replies to large echoes reach ``src``.

    An undersized hop on the return path fragments the replies (echo replies
    do not set DF), so ``src`` receives pieces no larger than that hop's MTU.
    """
    output = exec_or_empty(
        runtime,
        src,
        f"timeout 6 tcpdump -nv -l -c 40 -i any 'icmp and src host {dst}' "
        "2>/dev/null & sleep 1; "
        f"ping -n -c 3 -i 0.3 -W 1 -s {_LARGE_PAYLOAD} {dst} >/dev/null; wait",
        timeout=20.0,
    )
    lengths = [int(n) for n in re.findall(r"proto ICMP \(1\), length (\d+)", output)]
    return max(lengths) if lengths else None


class _ProbeNotMeasuredError(RuntimeError):
    """A probe command produced no usable measurement (empty or timed out)."""


def _df_passes(runtime: LabRuntime, src: str, dst: str, size: int) -> bool:
    reply = echo(runtime, src, dst, count=2, interval_sec=0.2, size=size, df=True)
    if not reply["measured"]:
        raise _ProbeNotMeasuredError(
            f"unmeasured DF ping from {src} to {dst} (size={size})"
        )
    return reply["received"] > 0


def largest_df_packet(runtime: LabRuntime, src: str, dst: str) -> int | None:
    """Largest don't-fragment IP packet from ``src`` that gets a reply (8-byte steps)."""
    low, high = _SMALL_PAYLOAD, _MAX_PAYLOAD
    if not _df_passes(runtime, src, dst, low):
        return None
    if _df_passes(runtime, src, dst, high):
        return high + 28
    while high - low > 8:
        middle = (low + high) // 2
        if _df_passes(runtime, src, dst, middle):
            low = middle
        else:
            high = middle
    return low + 28


def _link_ipv4(failure: Any, node: str, intf: str) -> str:
    """Data-plane IPv4 on ``node``'s topology interface ``intf``."""
    return iface_ipv4(
        failure.runtime, node, kernel_data_interface(failure.net_env, node, intf)
    )


def _mtu_ends(failure: Any, params: Any) -> dict[str, str] | None:
    """Endpoints whose traffic must cross the shrunk interface, and the probe.

    On a point-to-point link, the node sends don't-fragment echoes out of the
    shrunk interface to the far end's address on the directly connected link.
    On a shared segment, an end host on that segment pings the node's address
    there, and the replies leave through the shrunk interface.
    """
    host = params.host_name
    intf = resolve_default_intf(params.intf_name, failure.net_env, host)
    endpoint = f"{host}:{intf}"
    members = next(
        (
            [str(ep) for ep in tps]
            for _key, tps in iter_link_termination_points(failure.net_env)
            if endpoint in map(str, tps)
        ),
        [],
    )
    if len(members) == 2:
        peer, peer_intf = parse_endpoint(next(m for m in members if m != endpoint))
        address = _link_ipv4(failure, peer, peer_intf) if peer else ""
        if not address:
            return None
        return {"src": host, "dst": address, "probe": "forward_df"}
    src = next(
        (
            node
            for node, _intf in map(parse_endpoint, members)
            if node and node != host and _is_end_host(failure, node)
        ),
        None,
    )
    address = _link_ipv4(failure, host, intf)
    if src is None or not address:
        return None
    return {"src": src, "dst": address, "probe": "reply_size"}


def _largest_packet(runtime: LabRuntime, ends: dict[str, str]) -> int | None:
    measure = (
        largest_df_packet if ends["probe"] == "forward_df" else largest_reply_packet
    )
    return measure(runtime, ends["src"], ends["dst"])


def mtu_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    ends = _mtu_ends(failure, params)
    if ends is None:
        return False, {"error": "no_probe_path"}
    try:
        largest = _largest_packet(failure.runtime, ends)
    except _ProbeNotMeasuredError:
        return False, {**ends, "error": "probe_not_measured"}
    failure._audit_mtu = {**ends, "before_bytes": largest}
    return (largest or 0) >= _LARGE_PAYLOAD + 28, {**ends, "largest_bytes": largest}


def mtu_reduced(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Small packets still cross, but the largest packet that does is far smaller."""
    state = getattr(failure, "_audit_mtu", None) or {}
    before = state.get("before_bytes")
    if not before:
        return False, {"error": "no_baseline_packet_size"}
    try:
        after = _largest_packet(failure.runtime, state)
    except _ProbeNotMeasuredError:
        return False, build_verify_result(
            failure, False, {**state, "error": "probe_not_measured"}
        )
    verified = after is not None and after <= before // 2
    return verified, build_verify_result(
        failure, verified, {**state, "after_bytes": after}
    )


def _blackhole_ends(failure: Any, params: Any) -> dict[str, Any]:
    """An attached host, a live address in the prefix inject drops, and a control.

    The control address sits outside that prefix and is reached through the
    same router, so it stays reachable when only the prefix is blackholed.
    """
    runtime = failure.runtime
    router = params.host_name
    network = ipaddress.ip_network(failure.blackhole_network(params), strict=False)
    sources = failure.attached_hosts(params)
    inside: list[tuple[str, str]] = []
    outside: list[tuple[str, str]] = []
    addresses = lab_addresses(runtime)
    for node, rows in addresses.items():
        if node == router:
            continue
        for _intf, address in rows:
            ip = ipaddress.ip_interface(address).ip
            (inside if ip in network else outside).append((node, str(ip)))

    def first_reachable(src: str, candidates: list[tuple[str, str]]) -> str | None:
        # One reply shows the address is live and routed from ``src``; whether
        # the path is clean is the baseline's read, which retries lossy reads.
        ordered = sorted(candidates, key=lambda c: not c[0].startswith(_HOST_PREFIXES))
        for node, ip in ordered[:12]:
            if node != src and echo(runtime, src, ip, count=3)["received"] > 0:
                return ip
        return None

    # Hosts on another VRF or VLAN of the router may have no route to the prefix.
    for src in sources[:6]:
        dst = first_reachable(src, inside)
        if dst:
            # The control is routed by the router too: off the source's subnet.
            local = [
                ipaddress.ip_interface(address).network
                for _intf, address in addresses.get(src, [])
            ]
            remote = [
                (node, ip)
                for node, ip in outside
                if not any(ipaddress.ip_address(ip) in net for net in local)
            ]
            control = first_reachable(src, remote)
            if control is None and failure.lab_backend == "containerlab":
                # SR Linux data-plane addresses do not appear in Linux `ip addr`.
                # An established BGP peer is a live router beyond the injected
                # router and provides a control path outside the dropped prefix.
                peers = srl_bgp_established_peers(
                    exec_or_empty(
                        runtime,
                        router,
                        'sr_cli "show network-instance default protocols bgp neighbor"',
                    )
                )
                control = first_reachable(
                    src,
                    [
                        (router, ip)
                        for ip in sorted(peers)
                        if ipaddress.ip_address(ip) not in network
                        and not any(ipaddress.ip_address(ip) in net for net in local)
                    ],
                )
            return {
                "router": router,
                "network": str(network),
                "src": src,
                "dst": dst,
                "control_dst": control,
            }
    return {"router": router, "network": str(network), "sources": sources[:6]}


def _clean_echo(
    runtime: LabRuntime, src: str, dst: str, *, interface: str | None = None
) -> dict[str, Any]:
    """Echoes to a destination that should answer every one (see ``healthy_read``)."""
    read, reads = healthy_read(
        lambda: echo(runtime, src, dst, interface=interface),
        lambda r: r["loss_percent"],
    )
    return {**read, "reads": reads}


def blackhole_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    ends = _blackhole_ends(failure, params)
    failure._audit_blackhole = ends
    if not ends.get("dst") or not ends.get("control_dst"):
        return False, {**ends, "error": ends.get("error") or "no_live_destination"}
    target = _clean_echo(failure.runtime, ends["src"], ends["dst"])
    control = _clean_echo(failure.runtime, ends["src"], ends["control_dst"])
    ok = target["loss_percent"] == 0.0 and control["loss_percent"] == 0.0
    return ok, {**ends, "target": target, "control": control}


def blackhole_dropped(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Hosts behind the router lose the prefix; other destinations stay up."""
    ends = getattr(failure, "_audit_blackhole", None) or {}
    if not ends.get("dst") or not ends.get("control_dst"):
        return False, {"error": "no_baseline_path"}
    target = echo(failure.runtime, ends["src"], ends["dst"])
    control = _clean_echo(failure.runtime, ends["src"], ends["control_dst"])
    if not target["measured"] or not control["measured"]:
        return False, build_verify_result(
            failure,
            False,
            {
                **ends,
                "target": target,
                "control": control,
                "error": "probe_not_measured",
            },
        )
    control_ok = control["loss_percent"] == 0.0
    verified = target["received"] == 0 and control_ok
    return verified, build_verify_result(
        failure,
        verified,
        {
            **ends,
            "target": target,
            "control": control,
            "control_ok": control_ok,
        },
    )
