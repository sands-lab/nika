"""VRF import-policy symptoms and healthy controls (test-path only)."""

from __future__ import annotations

from nika.failures.support.polling import wait_until
from nika.failures.support.wireguard import site_lan
from nika.probes.results import build_verify_result


def _remote_prefixes(failure, params, routing):
    site, _, _ = site_lan(failure.net_env, params.host_name, params.vrf_name)
    return (set(routing["overlay"]) & set(routing["vrf"])) - {
        lan.prefix for lan in site.lans
    }


def vrf_import_baseline(failure, params):
    def healthy():
        failure._audit_vrf_routing = failure.routing_readings(params)
        failure._audit_vrf_paths = failure.path_readings(params)
        routing = failure._audit_vrf_routing
        return (
            bool(routing["peers"])
            and bool(_remote_prefixes(failure, params, routing))
            and bool(routing["handshakes"])
            and all(
                age is not None and age < 180 for age in routing["handshakes"].values()
            )
            and all(received == 4 for received in failure._audit_vrf_paths.values())
        )

    ok = wait_until(healthy, 120, interval_s=3)
    return ok, {
        "paths_received": failure._audit_vrf_paths,
        **failure._audit_vrf_routing,
    }


def vrf_import_routes_lost(failure, params):
    baseline = getattr(failure, "_audit_vrf_routing", None)
    if not baseline:
        return False, {"error": "no_healthy_vrf_baseline"}
    remote = _remote_prefixes(failure, params, baseline)
    routing, paths = {}, {}

    def withdrawn():
        nonlocal routing, paths
        routing = failure.routing_readings(params)
        paths = failure.path_readings(params)
        return (
            bool(remote)
            and not remote & set(routing["vrf"])
            and set(baseline["overlay"]) <= set(routing["overlay"])
            and set(baseline["peers"]) <= set(routing["peers"])
            and bool(routing["handshakes"])
            and all(
                age is not None and age < 180 for age in routing["handshakes"].values()
            )
            and paths["remote"] == 0
            and all(
                received == 4 for name, received in paths.items() if name != "remote"
            )
        )

    ok = wait_until(withdrawn, 90, interval_s=3)
    return ok, build_verify_result(
        failure,
        ok,
        {
            "remote_prefixes_before": sorted(remote),
            "paths_received": paths,
            **routing,
        },
    )
