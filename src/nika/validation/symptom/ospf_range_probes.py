"""Observe area reachability and summary LSAs across an OSPF ABR."""

from __future__ import annotations

import ipaddress
import json
import re

from nika.failures.support.benchmark_targets import hosts_behind_router
from nika.failures.support.ospf_config import ospf_area_prefixes
from nika.failures.support.polling import wait_until
from nika.failures.support.router_ops import native_fault_ops, native_router_profile
from nika.failures.support.routing_state import ospf_routes as _ospf_routes
from nika.net_env.native_routers import router_sketches
from nika.probes.network import ping_stats
from nika.probes.results import build_verify_result
from nika.validation.symptom.ospf_probes import (
    _connected_routes,
    _ospf_intf_neighbor_full,
)


def _probe_ends(failure, branch, abr):
    sketches = router_sketches(failure.net_env)
    backbone = {
        ipaddress.IPv4Network(prefix)
        for config, _ in sketches.values()
        for prefix, area in ospf_area_prefixes(config)
        if area in {"0", "0.0.0.0"}
    }
    src = None
    for name in sorted(failure.net_env.lab.machines):
        if name in sketches:
            continue
        path = f"{name}.startup"
        if not failure.net_env.lab.fs.exists(path):
            continue
        startup = failure.net_env.lab.fs.readtext(path)
        if any(
            ipaddress.IPv4Interface(address).ip in network
            for address in re.findall(r"ip addr add ([0-9./]+) dev", startup)
            for network in backbone
        ):
            src = name
            break
    # The distribution gateway answers on an access subnet on each router OS.
    destinations = [
        ipaddress.IPv4Interface(address)
        for host in branch["members"]
        for address in re.findall(r"ip addr add ([0-9./]+) dev", sketches[host][1])
        if str(ipaddress.IPv4Interface(address).network) in branch["prefixes"]
        and ipaddress.IPv4Interface(address).network.prefixlen < 31
    ]
    if not src or not destinations:
        raise ValueError(
            "No backbone host and non-backbone access gateway for OSPF range probe"
        )
    gateway = min(destinations, key=lambda a: int(a.ip))
    distribution = next(
        host
        for host in branch["members"]
        if str(gateway) in re.findall(r"ip addr add ([0-9./]+) dev", sketches[host][1])
    )
    inside = hosts_behind_router(failure.net_env, distribution)
    abr_addresses = [
        ipaddress.IPv4Interface(address)
        for address in re.findall(r"ip addr add ([0-9./]+) dev", sketches[abr][1])
        if str(ipaddress.IPv4Interface(address).network) in branch["prefixes"]
    ]
    if not inside or not abr_addresses:
        raise ValueError("No intra-area host and ABR address for OSPF range probe")
    return {
        "src": src,
        "dst": str(gateway.ip),
        "control_src": inside[0],
        "control_dst": str(min(abr_addresses, key=lambda a: int(a.ip)).ip),
    }


def _summary_ids(failure, host):
    ops = native_fault_ops(failure, host, "ospf_summary_lsa_ids")
    if ops is not None:
        return ops.ospf_summary_lsa_ids("0.0.0.0")
    output = failure.runtime.exec(host, "vtysh -c 'show ip ospf database summary json'")
    return frr_summary_lsa_ids(output, "0.0.0.0")


def frr_summary_lsa_ids(output: str, area: str) -> set[str]:
    """Live Type-3 LSA IDs from FRR's area-scoped detailed JSON."""
    data = json.loads(output)
    rows = data["summaryLinkStates"]["areas"].get(area, [])
    return {row["linkStateId"] for row in rows if row["lsaAge"] < 3600}


def _snapshot(failure, branch, ends):
    prefixes = set(branch["prefixes"])
    routers = sorted(branch["interfaces"])
    routes = {
        host: sorted(
            prefixes & (_ospf_routes(failure, host) | _connected_routes(failure, host))
        )
        for host in routers
    }
    full = {
        f"{host}:{intf}": _ospf_intf_neighbor_full(failure, host, intf)
        for host in routers
        for intf in branch["interfaces"][host]
    }
    return {
        "routes": routes,
        "full": full,
        "summaries": sorted(_summary_ids(failure, branch["backbone_observer"])),
        "intra_area_loss_percent": ping_stats(
            failure.runtime,
            ends["control_src"],
            ends["control_dst"],
            count=3,
            interval_sec=0.2,
        ).loss_percent,
        "loss_percent": ping_stats(
            failure.runtime, ends["src"], ends["dst"], count=5, interval_sec=0.2
        ).loss_percent,
    }


def _healthy(branch, snapshot):
    prefixes = set(branch["prefixes"])
    ids = {str(ipaddress.IPv4Network(p).network_address) for p in prefixes}
    return (
        all(set(routes) == prefixes for routes in snapshot["routes"].values())
        and bool(snapshot["full"])
        and all(value is True for value in snapshot["full"].values())
        and ids <= set(snapshot["summaries"])
        and snapshot["loss_percent"] == 0
        and snapshot["intra_area_loss_percent"] == 0
    )


def area_range_baseline(failure, params):
    branch = failure.branch(params)
    ends = _probe_ends(failure, branch, params.host_name)
    # Suppression can block DHCP renewal. Check the lease path at baseline,
    # then use the Linux ABR and access gateway for every control observation.
    source = failure.net_env.machine_identities.get(ends["control_src"])
    lease_path = None
    if (
        source
        and "dhcp_client" in source.capabilities
        and native_router_profile(failure.net_env, params.host_name) is None
    ):
        lease_path = ends["control_src"], ends["control_dst"]
        ends.update(control_src=params.host_name, control_dst=ends["dst"])
    latest = {}

    def ready():
        latest.update(_snapshot(failure, branch, ends))
        if lease_path:
            latest["lease_path_loss_percent"] = ping_stats(
                failure.runtime, *lease_path, count=3, interval_sec=0.2
            ).loss_percent
        return (
            _healthy(branch, latest) and latest.get("lease_path_loss_percent", 0) == 0
        )

    ok = wait_until(ready, 180, interval_s=3)
    if ok:
        failure._audit_ospf_range = {
            "host": params.host_name,
            "branch": branch,
            "ends": ends,
            "before": dict(latest),
        }
    return ok, {**ends, "branch": branch, "before": latest}


def area_range_suppressed(failure, params):
    base = getattr(failure, "_audit_ospf_range", None)
    if not base or base["host"] != params.host_name:
        return False, {"error": "no_healthy_area_range_baseline"}
    branch = base["branch"]
    prefixes = set(branch["prefixes"])
    ids = {str(ipaddress.IPv4Network(p).network_address) for p in prefixes}
    latest = {}

    def suppressed():
        latest.update(_snapshot(failure, branch, base["ends"]))
        return (
            all(set(latest["routes"][host]) == prefixes for host in branch["members"])
            and all(not latest["routes"][host] for host in branch["observers"])
            and latest["full"] == base["before"]["full"]
            and not ids.intersection(latest["summaries"])
            and set(base["before"]["summaries"]) - ids <= set(latest["summaries"])
            and latest["loss_percent"] == 100
            and latest["intra_area_loss_percent"] == 0
        )

    ok = wait_until(suppressed, 180, interval_s=3)
    return ok, build_verify_result(failure, ok, {**base, "after": latest})


def area_range_restored(failure, params):
    base = getattr(failure, "_audit_ospf_range", None)
    if not base or base["host"] != params.host_name:
        return False, {"error": "no_healthy_area_range_baseline"}
    latest = {}

    def restored():
        latest.update(_snapshot(failure, base["branch"], base["ends"]))
        return _healthy(base["branch"], latest)

    ok = wait_until(restored, 180, interval_s=3)
    return ok, {**base["ends"], "restored": latest}
