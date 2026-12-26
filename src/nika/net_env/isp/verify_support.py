"""Shared ISP verification selection and contract probe declarations."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

from nika.net_env.contract import ValidationContract
from nika.net_env.isp.traffic_stubs import IspTrafficAttachment
from nika.net_env.routing.bgp.plan import BgpPlan
from nika.net_env.routing.fib import FibRoute, verify_fib
from nika.net_env.routing.igp.plan import RoutingPlan, igp_components
from nika.net_env.verify import build_lab_verify_result
from nika.probes.collection import VerifyCollection


def sample_traffic(
    traffic: IspTrafficAttachment | None,
    contract: ValidationContract | None = None,
    bgp_plan: BgpPlan | None = None,
) -> IspTrafficAttachment | None:
    if traffic is None:
        return None
    selected = set()
    by_router = {host.router_device: host for host in traffic.hosts}
    for component in igp_components(traffic.plan):
        hosts = [by_router[router] for router in component if router in by_router]
        if hosts:
            selected.update((hosts[0].host_name, hosts[-1].host_name))
    if contract:
        selected.update(
            entity.name
            for intent in contract.intents
            for entity in (intent.source, intent.destination)
            if entity is not None and entity.kind == "endpoint"
        )
    if bgp_plan:
        selected.add(str(bgp_plan.inventory.get("data_plane_observer_host") or ""))
    return replace(
        traffic,
        hosts=tuple(host for host in traffic.hosts if host.host_name in selected),
        edge_links=tuple(
            edge for edge in traffic.edge_links if edge.host_name in selected
        ),
    )


def finish_isp_checks(
    runtime: VerifyCollection, scenario: str, checks: dict, details: dict
) -> dict:
    return runtime.finish(
        build_lab_verify_result(
            scenario_name=scenario,
            verified=all(checks.values()),
            checks=checks,
            details=details,
        )
    )


def check_forwarding(
    runtime: VerifyCollection,
    plan: RoutingPlan,
    command: str,
    parse: Callable[[Any], tuple[FibRoute, ...]],
    checks: dict,
    details: dict,
) -> None:
    """Collect errors per router so a malformed FIB cannot hide other paths."""
    fibs, errors = {}, {}
    for node in plan.nodes:
        try:
            fibs[node.device_name] = parse(runtime.json(node.device_name, command))
        except (ValueError, TypeError, KeyError) as exc:
            errors[node.device_name] = str(exc)
    report = verify_fib(plan, fibs, errors=errors)
    checks["fib_all_pairs_reachable"] = report["all_pairs_reachable"]
    checks["fib_shortest_paths"] = report["shortest_paths"]
    details["fib"] = report
