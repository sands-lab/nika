"""BGP session, AS-mismatch, and max-prefix symptom probes."""

from __future__ import annotations

import re
import time
from typing import Any

from nika.probes.network import ping_stats
from nika.probes.results import build_verify_result
from nika.probes.routing import POLL_SEC as _POLL_SEC
from nika.validation.symptom.routing_adjacencies import (
    _all_lost,
    _some_lost,
    adjacency_baseline,
    watch_adjacencies,
)


def bgp_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    return adjacency_baseline(failure, params.host_name, ("bgp",))


def bgp_all_lost(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Every remote BGP peer of the router loses its session."""
    return watch_adjacencies(
        failure, params.host_name, _all_lost, expect="every_peer_drops_bgp"
    )


def bgp_some_lost(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Remote BGP peers of the router lose their sessions."""
    return watch_adjacencies(
        failure, params.host_name, _some_lost, expect="peers_drop_bgp"
    )


def _bad_peer_as(lost: list[str], kept: list[str], notes: dict) -> bool:
    # A peer that expects the router's old AS refuses its OPEN with
    # "Bad Peer AS" and the session stays down. Peers configured with
    # ``remote-as external`` accept any AS and may stay up.
    return any(
        "bad peer as"
        in re.sub(
            r"[-_]", " ", str(notes.get(key, {}).get("notification") or "")
        ).lower()
        for key in lost
    )


def bgp_bad_peer_as(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Remote peers refuse the router's OPEN with "Bad Peer AS"; sessions stay down."""
    # The injector restarts bgpd, so the loss must outlast a normal restart.
    return watch_adjacencies(
        failure,
        params.host_name,
        _bad_peer_as,
        expect="peers_refuse_the_router_with_bad_peer_as",
        confirm_sec=30.0,
        reconnect=True,
    )


def _customer_reach(failure: Any, params: Any) -> dict[str, Any] | None:
    """Pings from the customer site whose only route rides the session."""
    site = failure.customer_route(params.receiver_name, params.peer_name)
    if site is None:
        return None
    host, target = str(site["host"]), str(site["service_address"])
    stats = ping_stats(failure.runtime, host, target, count=5, interval_sec=0.2)
    return {"customer_host": host, "service": target, "received": stats.received}


def max_prefix_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The flooding peer's session is up and the customer site reaches its service."""
    ok, details = adjacency_baseline(
        failure, params.receiver_name, ("bgp",), bgp_observers=[params.peer_name]
    )
    reach = _customer_reach(failure, params)
    if reach is not None:
        details["customer_reach"] = reach
        ok = ok and reach["received"] > 0
    return ok, details


def _max_prefix_cease(lost: list[str], kept: list[str], notes: dict) -> bool:
    # Only an exceeded limit makes the receiver send this Cease subcode.
    return _all_lost(lost, kept, notes) and all(
        "maximum number of prefixes"
        in str(notes.get(key, {}).get("notification") or "").lower()
        for key in lost
    )


def max_prefix_cease(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The peer's session is down with the receiver's max-prefix Cease notification.

    The customer site whose route rode only that session loses its service.
    """
    ok, result = watch_adjacencies(
        failure,
        params.receiver_name,
        _max_prefix_cease,
        expect="peer_receives_cease_maximum_prefixes_and_session_stays_down",
    )
    reach = _customer_reach(failure, params)
    if reach is None:
        return ok, result
    # Withdrawals reach the far end of the receiver's AS within seconds.
    deadline = time.monotonic() + 30.0
    while reach["received"] and time.monotonic() < deadline:
        time.sleep(_POLL_SEC)
        reach = _customer_reach(failure, params) or reach
    ok = ok and reach["received"] == 0
    details = dict(result.get("details") or {})
    details["customer_reach"] = reach
    return ok, build_verify_result(failure, ok, details)
