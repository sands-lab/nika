"""Vendor- and scenario-aware routing-state readers shared by failures and probes."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from nika.failures.rca.inventory import iter_link_termination_points, parse_endpoint
from nika.failures.support.router_ops import native_router_profile, router_fault_ops
from nika.probes.exec import exec_or_empty
from nika.probes.routing import (
    frr_isis_neighbors,
    normalize_prefix,
    route_query,
)

if TYPE_CHECKING:
    from nika.runtime.base import LabRuntime

HOST_PREFIXES = ("client", "pc", "web", "service", "host", "server")


def native_profile(failure: Any, node: str) -> str | None:
    net_env = getattr(failure, "net_env", None)
    if net_env is None:
        return None
    return native_router_profile(net_env, node)


def lab_routers(failure: Any) -> list[str]:
    """Router names from the scenario's machine roles, else non-host lab nodes."""
    net_env = failure.net_env
    routers = getattr(net_env, "routers", None)
    if not routers:
        try:
            net_env.load_machines()
            routers = net_env.routers
        except Exception:  # noqa: BLE001 - labs without a Kathara definition
            routers = None
    if not routers:
        routers = [
            node
            for node in failure.runtime.list_nodes()
            if not node.startswith(HOST_PREFIXES)
        ]
    return sorted(routers)


def facing_interfaces(failure: Any, host: str) -> dict[str, set[str]]:
    """Routers linked to ``host``, each with its interfaces on those links."""
    net_env = failure.net_env
    routers = set(lab_routers(failure))
    facing: dict[str, set[str]] = {}
    for _key, tps in iter_link_termination_points(net_env):
        ends = [parse_endpoint(tp) for tp in tps]
        if host not in {node for node, _ in ends}:
            continue
        for node, intf in ends:
            if node and intf and node != host and node in routers:
                facing.setdefault(node, set()).add(intf)
    return facing


def isis_neighbors(
    runtime: LabRuntime, router: str, *, profile: str | None = None
) -> list[dict] | None:
    """IS-IS neighbor rows across FRR, SR Linux, IOS XR, and RouterOS."""
    if profile == "iosxr":
        from nika.net_env.isp.iosxr import parse_iosxr_isis_adjacencies
        from nika.service.lab.iosxr_api import CLI_COMMAND

        out = exec_or_empty(
            runtime,
            router,
            CLI_COMMAND.format(command="show isis adjacency"),
            timeout=30,
        )
        try:
            return [
                {"system": system, "intf": intf, "state": "Up"}
                for system, intf in parse_iosxr_isis_adjacencies(out)
            ]
        except ValueError:
            return None
    if profile == "routeros":
        from nika.net_env.utils.routeros.parse import routeros_terse_rows
        from nika.service.lab.routeros_api import CLI_COMMAND

        out = exec_or_empty(
            runtime,
            router,
            CLI_COMMAND.format(command="/routing/isis/neighbor/print terse"),
            timeout=30,
        )
        try:
            rows = routeros_terse_rows(out)
        except ValueError:
            return None
        return [
            {
                "system": row.get("srcid", ""),
                "intf": row.get("interface", "").split("%", 1)[0],
                "state": row.get("state", ""),
            }
            for row in rows
        ]
    return frr_isis_neighbors(runtime, router, profile=profile)


def isis_routes(failure: Any, router: str) -> set[str] | None:
    """Prefixes ``router`` installs from IS-IS; ``None`` when unreadable."""
    runtime = failure.runtime
    profile = native_profile(failure, router)
    if getattr(runtime, "backend", None) == "containerlab" and profile is None:
        return runtime.lab_api.srl_routes(router, "isis")
    if profile == "iosxr":
        from nika.service.lab.iosxr_api import CLI_COMMAND

        out = route_query(
            runtime, router, CLI_COMMAND.format(command="show route ipv4 isis"), 30
        )
        # XR always prints a header, so empty output is a failed read.
        if not out or not out.strip():
            return None
        found = {
            normalize_prefix(token)
            for token in re.findall(
                r"^\s*i(?:\s+LE?[12])?\s+(\d+\.\d+\.\d+\.\d+/\d+)\s",
                out,
                re.M,
            )
        }
        return {prefix for prefix in found if prefix}
    if profile == "routeros":
        from nika.net_env.utils.routeros.parse import routeros_terse_rows
        from nika.service.lab.routeros_api import CLI_COMMAND

        out = route_query(
            runtime,
            router,
            CLI_COMMAND.format(
                command="/routing/route/print terse where isis and active and afi=ip"
            ),
            30,
        )
        if out is None:
            return None
        try:
            rows = routeros_terse_rows(out)
        except ValueError:
            return None
        found = {
            normalize_prefix(row["dst-address"]) for row in rows if "dst-address" in row
        }
        return {prefix for prefix in found if prefix}
    out = route_query(runtime, router, "ip -4 route show proto isis", 15)
    if out is None:
        return None
    found = {
        normalize_prefix(line.split()[0]) for line in out.splitlines() if line.strip()
    }
    return {prefix for prefix in found if prefix}


def ospf_routes(failure: Any, router: str) -> set[str]:
    """Active IPv4 prefixes the router learned through OSPF."""
    ops = router_fault_ops(failure, router)
    if ops is not None:
        return ops.ospf_routes()
    if failure.runtime.backend == "containerlab":
        return failure.runtime.lab_api.srl_routes(router, "ospf")
    out = route_query(
        failure.runtime, router, "ip -4 route show proto ospf", timeout=15
    )
    if out is None:
        raise ValueError(f"Unreadable OSPF routes on {router!r}")
    return {line.split()[0] for line in out.splitlines() if line.strip()}
