"""Test-path observations for BGP import prefix-length rejection."""

from __future__ import annotations

from nika.failures.support.polling import wait_until
from nika.probes.network import ping_stats
from nika.probes.results import build_verify_result
from nika.validation.symptom.bgp_route_probes import _policy_probe_ends


def prefix_length_baseline(failure, params):
    """Record learned business routes, Established peers and endpoint health."""
    ends = _policy_probe_ends(failure, params.host_name)
    if "error" in ends:
        return False, ends
    reading = {}

    def healthy():
        peers, routes = failure._state(params.host_name)
        loss = ping_stats(
            failure.runtime, ends["src"], ends["dst"], count=5
        ).loss_percent
        reading.update(peers=sorted(peers), routes=sorted(routes), loss=loss)
        return bool(peers and routes) and loss == 0.0

    verified = wait_until(healthy, 90, interval_s=3)
    failure._audit_prefix_lengths = {**reading, "ends": ends}
    return verified, {**reading, **ends}


def prefix_length_drops_routes(failure, params):
    """Imports disappear and traffic fails while the same peers stay up."""
    baseline = getattr(failure, "_audit_prefix_lengths", None)
    if not baseline:
        return False, {"error": "no_healthy_baseline"}
    ends = baseline["ends"]
    reading = {}

    def rejected():
        peers, routes = failure._state(params.host_name)
        missing = set(baseline["routes"]) - routes
        loss = ping_stats(
            failure.runtime, ends["src"], ends["dst"], count=5
        ).loss_percent
        reading.update(
            peers=sorted(peers),
            routes=sorted(routes),
            missing=sorted(missing),
            loss=loss,
        )
        return (
            set(baseline["peers"]) <= peers
            and not routes
            and bool(missing)
            and loss == 100.0
        )

    verified = wait_until(rejected, 90, interval_s=3)
    return verified, build_verify_result(
        failure, verified, {"baseline": baseline, **reading}
    )
