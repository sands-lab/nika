"""Link-down and link-detach path symptom probes (test-path only)."""

from __future__ import annotations

import time
from typing import Any

from nika.failures.rca.inventory import (
    kernel_data_interface,
    link_peer,
    resolve_default_intf,
)
from nika.failures.support.addressing import address_baseline, address_unreachable
from nika.failures.support.oracle import is_ip_node
from nika.failures.support.path_probes import (
    clean_echo,
    direct_peer_probe,
    echo,
    is_end_host,
    link_ipv4,
    link_probe_path,
)
from nika.probes.results import build_verify_result
from nika.runtime.base import LabRuntime

LINK_READS = 3
LINK_READ_GAP_SEC = 5.0


def link_path_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Echo replies across the link before inject.

    An end host's attachment is observed from a peer that pings the host's
    address. Any other link is observed on a path across it and, where both
    ends hold addresses, between its two ends: a redundant link can fail
    without changing any end-to-end path.
    """
    host = params.host_name
    if is_end_host(failure, host):
        intf = resolve_default_intf(params.intf_name, failure.net_env, host)
        failure._audit_link_path = {"mode": "end_host"}
        ok, evidence = address_baseline(failure, host, intf)
        return ok, {"mode": "end_host", **evidence}
    path = link_probe_path(failure, params)
    before = None
    if path is not None and path.echo_ip:
        before = clean_echo(failure.runtime, path.src_host, path.echo_ip)
    adjacent = None
    if (peer := direct_peer_probe(failure, params)) is not None:
        interface, address = peer
        adjacent = {
            **clean_echo(failure.runtime, host, address, interface=interface),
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
        not is_end_host(failure, host)
        and peer
        and all(is_ip_node(failure.net_env, node) for node in (host, peer[0]))
        and (dst := link_ipv4(failure, host, intf))
        and link_ipv4(failure, *peer)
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
