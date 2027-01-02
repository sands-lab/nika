"""MTU mismatch and static-route blackhole symptom probes (test-path only)."""

from __future__ import annotations

import ipaddress
import re
from typing import Any

from nika.failures.rca.inventory import (
    iter_link_termination_points,
    parse_endpoint,
    resolve_default_intf,
)
from nika.failures.support.addressing import lab_addresses
from nika.failures.support.path_probes import (
    clean_echo,
    echo,
    is_end_host,
    link_ipv4,
)
from nika.failures.support.routing_state import HOST_PREFIXES as _HOST_PREFIXES
from nika.probes.exec import exec_or_empty
from nika.probes.results import build_verify_result
from nika.probes.routing import srl_bgp_established_peers
from nika.runtime.base import LabRuntime

# Echo payloads: one that fits a 1500-byte MTU with room to spare, the
# largest that fits, and a small one that fits any MTU.
_LARGE_PAYLOAD = 1400
_MAX_PAYLOAD = 1472
_SMALL_PAYLOAD = 64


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
        address = link_ipv4(failure, peer, peer_intf) if peer else ""
        if not address:
            return None
        return {"src": host, "dst": address, "probe": "forward_df"}
    src = next(
        (
            node
            for node, _intf in map(parse_endpoint, members)
            if node and node != host and is_end_host(failure, node)
        ),
        None,
    )
    address = link_ipv4(failure, host, intf)
    if src is None or not address:
        return None
    return {"src": src, "dst": address, "probe": "reply_size"}


def _largest_packet(runtime: LabRuntime, ends: dict[str, str]) -> int | None:
    if ends["probe"] == "forward_df":
        return largest_df_packet(runtime, ends["src"], ends["dst"])
    largest = largest_reply_packet(runtime, ends["src"], ends["dst"])
    if largest is not None:
        return largest
    # A veth peer on a Linux bridge silently drops received frames above its MTU,
    # so large echoes never elicit fragmented replies; fall back to a DF search
    # (which still requires small echoes to pass first).
    return largest_df_packet(runtime, ends["src"], ends["dst"])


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


def blackhole_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    ends = _blackhole_ends(failure, params)
    failure._audit_blackhole = ends
    if not ends.get("dst") or not ends.get("control_dst"):
        return False, {**ends, "error": ends.get("error") or "no_live_destination"}
    target = clean_echo(failure.runtime, ends["src"], ends["dst"])
    control = clean_echo(failure.runtime, ends["src"], ends["control_dst"])
    ok = target["loss_percent"] == 0.0 and control["loss_percent"] == 0.0
    return ok, {**ends, "target": target, "control": control}


def blackhole_dropped(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Hosts behind the router lose the prefix; other destinations stay up."""
    ends = getattr(failure, "_audit_blackhole", None) or {}
    if not ends.get("dst") or not ends.get("control_dst"):
        return False, {"error": "no_baseline_path"}
    target = echo(failure.runtime, ends["src"], ends["dst"])
    control = clean_echo(failure.runtime, ends["src"], ends["control_dst"])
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
