"""Distinguish missing BGP IPv4 activation from route-policy rejection."""

from __future__ import annotations

from nika.failures.support.polling import wait_until
from nika.probes.results import build_verify_result


def ipv4_family_baseline(failure, params):
    baseline = failure.record_baseline(params)
    failure._audit_ipv4_family = dict(baseline)
    return True, baseline


def ipv4_family_missing(failure, params):
    baseline = getattr(failure, "_audit_ipv4_family", None)
    if not baseline:
        return False, {"error": "no_healthy_ipv4_family_baseline"}
    reading = {}

    def missing():
        status = failure.ipv4_status(params.host_name, baseline["neighbor_ip"])
        prefixes = failure.ipv4_prefixes(params.host_name, baseline["neighbor_ip"])
        reading.update(status)
        reading["prefixes"] = sorted(prefixes)
        return (
            not status["configured"]
            and not status["negotiated"]
            and status["state"] == "Established"
            and status["received_prefix_count"] == 0
            and not prefixes
        )

    ok = wait_until(missing, 120, interval_s=3)
    return ok, build_verify_result(
        failure,
        ok,
        {
            "host": params.host_name,
            "neighbor_ip": baseline["neighbor_ip"],
            "baseline": baseline,
            **reading,
        },
    )
