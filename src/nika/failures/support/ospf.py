"""OSPF adjacency and route state shared by failure recovery checks."""

import json

from nika.failures.support.ospf_topology import ospf_link_peer
from nika.platforms import native_fault_ops, platform_fault_ops
from nika.platforms.frr.common import router_lsa_origins as router_lsa_origins
from nika.platforms.srlinux.common import srl_subif
from nika.runtime.base import RuntimeCapabilityError
from nika.utils.polling import wait_until


def frr_full_adjacencies(raw: str) -> list[tuple[str, str]]:
    """Preserve duplicate Full entries when selecting single-adjacency bindings."""
    neighbors = json.loads(raw).get("neighbors")
    if not isinstance(neighbors, dict):
        raise ValueError("Unreadable OSPF neighbors")
    return [
        (router_id, str(entry.get("ifaceName", "")))
        for router_id, entries in neighbors.items()
        for entry in (entries if isinstance(entries, list) else [entries])
        if isinstance(entry, dict) and str(entry.get("nbrState", "")).startswith("Full")
    ]


def full_frr_neighbors(raw: str) -> set[tuple[str, str]]:
    return set(frr_full_adjacencies(raw))


def ospf_health(failure, host: str) -> dict[str, set]:
    """Read Full neighbors and installed OSPF routes for recovery checks."""
    from nika.failures.support.routing_state import ospf_routes

    ops = platform_fault_ops(failure, host, "ospf_neighbors")
    full = {
        (n.router_id, n.interface)
        for n in ops.ospf_neighbors()
        if n.state.lower().startswith("full")
    }
    return {"neighbors": full, "routes": ospf_routes(failure, host)}


def srl_ospf_interface(failure, host, intf, *, state=True):
    instance = failure.runtime.lab_api.srl_protocol_instance(host, "ospf", state=state)
    for area in instance.get("area", []):
        for interface in area.get("interface", []):
            if interface["interface-name"] == srl_subif(intf):
                path = f"/network-instance default protocols ospf instance {instance['name']} area {area['area-id']} interface {interface['interface-name']}"
                return path, interface
    raise RuntimeCapabilityError(f"No OSPF binding on {host}:{intf}")


def srl_restore_lines(api, host, path):
    flat = api.srl_exec_cli(host, f"info flat from running {path}")
    return [
        line.removeprefix("set ")
        for line in flat.splitlines()
        if line.startswith("set /")
    ]


def routing_restored(failure, baseline):
    """Require every original neighbor and route, allowing additional ones."""
    for host, before in baseline.items():
        current = ospf_health(failure, host)
        if any(not values <= current[key] for key, values in before.items()):
            return False
    return True


def _ospf_link_full(failure, host: str, intf: str) -> bool:
    return platform_fault_ops(
        failure, host, "ospf_interface_neighbor_full"
    ).ospf_interface_neighbor_full(intf)


def ospf_route_prefixes(failure, host: str, *, selected: bool) -> set[str]:
    """Binding recovery counts all FRR prefixes. Link health counts selected routes."""
    ops = native_fault_ops(failure, host, "ospf_routes")
    if ops is not None:
        return ops.ospf_routes()
    if selected and failure.lab_backend == "containerlab":
        return failure.runtime.lab_api.srl_routes(host, "ospf")
    raw = failure.runtime.exec(host, "vtysh -c 'show ip route ospf json'")
    table = json.loads(raw)
    if not selected:
        return set(table)
    return {
        prefix
        for prefix, routes in table.items()
        if any(row.get("selected") for row in routes)
    }


def link_settings(net_env, params, read):
    """Read the injected interface first, then its peer if still present."""
    host, intf = params.host_name, params.intf_name
    local = read(host, intf)
    peer = ospf_link_peer(net_env, host, intf)
    return local, read(*peer) if peer else None


def ospf_link_health(failure, params) -> dict:
    """Read adjacency, link state, and routes at both ends of the selected link."""
    host, intf = params.host_name, params.intf_name
    peer = ospf_link_peer(failure.net_env, host, intf)
    if peer is None:
        raise RuntimeCapabilityError(f"No OSPF router peer for {host!r} {intf!r}")
    return {
        node: {
            "full": _ospf_link_full(failure, node, interface),
            "interface_up": failure.runtime.get_interface_operstate(node, interface)
            == "up",
            "routes": sorted(ospf_route_prefixes(failure, node, selected=True)),
        }
        for node, interface in ((host, intf), peer)
    }


def wait_for_link(failure, params, baseline):
    """Wait for both interfaces, Full adjacency and all original routes."""
    health = {}

    def healthy():
        health.update(failure.link_health(params))
        return all(
            row["full"]
            and row["interface_up"]
            and set(baseline[node]["routes"]) <= set(row["routes"])
            for node, row in health.items()
        )

    return wait_until(healthy, 120, interval_s=3), health
