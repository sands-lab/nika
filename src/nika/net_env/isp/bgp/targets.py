"""Inventory-backed BGP fault targets for ISP deployments."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nika.failures.support.benchmark_targets import loaded_inventory
from nika.net_env.isp.identity import is_isp_scenario
from nika.net_env.isp.inject_targets import (
    business_originated,
    customer_route_session,
    enrich_isp_symptom_params,
    isp_inject_params,
    isp_protocol_for,
)

if TYPE_CHECKING:
    from nika.failures.base import Failure
    from nika.failures.support.benchmark_targets import InjectTargetContext


def _compile_inventory(
    scenario: str,
    *,
    igp: str,
    bgp_mode: str,
    rpki: bool = False,
    rtbh: bool = False,
    backend: str | None = None,
    device_profile: str | None = None,
):
    """Compile the ISP plan for ``scenario`` and return it with its BGP inventory.

    Compile eBGP with the security profiles declared by its deployment.
    """
    from nika.net_env.isp.bgp import compile_bgp_plan
    from nika.net_env.isp.identity import isp_topo_from_scenario
    from nika.net_env.isp.igp import IspConfig, compile_isp_plan

    isp_plan = compile_isp_plan(
        IspConfig(topology=isp_topo_from_scenario(scenario), igp=igp)  # type: ignore[arg-type]
    )
    bgp = compile_bgp_plan(
        isp_plan,
        bgp_mode,
        rpki=rpki,
        rtbh=rtbh,
        customer_site=backend != "containerlab" or device_profile == "sonic",
    )
    assert bgp is not None
    return isp_plan, bgp.inventory


def _originator_inventory(
    failure_cls: type[Failure], ctx: InjectTargetContext
) -> tuple[dict, dict]:
    """Return ``(inventory, bgp_inventory)`` with BGP originators for an ISP scenario.

    Uses the loaded scenario inventory when it has originated prefixes, else
    compiles the ISP plan from ``ctx.isp_options`` (or the failure's protocol needs).
    """
    inventory = loaded_inventory(ctx.net_env)
    bgp_inv = inventory.get("bgp")
    if not isinstance(bgp_inv, dict) or not bgp_inv.get("originated"):
        isp_opts = ctx.isp_options or isp_protocol_for(failure_cls, {"bgp"})
        isp_plan, bgp_inv = _compile_inventory(
            ctx.scenario,
            igp=str(isp_opts.get("igp") or "ospf"),
            bgp_mode=str(isp_opts.get("bgp_mode") or "ebgp"),
            rpki=bool(isp_opts.get("rpki")),
            backend=isp_opts.get("backend"),
            device_profile=isp_opts.get("device_profile"),
        )
        inventory = dict(isp_plan.inventory)
        inventory["bgp"] = bgp_inv
    return inventory, bgp_inv


def advertisement_target(
    failure_cls: type[Failure], ctx: InjectTargetContext
) -> dict[str, str] | None:
    """Select a business prefix and its originator for an inventory-backed lab."""
    if not is_isp_scenario(ctx.scenario):
        return None
    inventory, bgp = _originator_inventory(failure_cls, ctx)
    return isp_inject_params(ctx.failure, inventory, bgp, rng=ctx.rng)


def advertisement_options(
    failure_cls: type[Failure], ctx: InjectTargetContext, base: dict[str, str]
) -> list[dict[str, str]] | None:
    """Pair each originated business prefix with its own probe."""
    if not is_isp_scenario(ctx.scenario):
        return None
    inventory, bgp = _originator_inventory(failure_cls, ctx)
    rows = []
    for item in sorted(
        business_originated(bgp),
        key=lambda row: (
            str(row.get("device") or ""),
            str(row.get("prefix") or ""),
        ),
    ):
        host = str(item.get("device") or "")
        prefix = str(item.get("prefix") or "")
        if not host:
            continue
        row = {**base, "host_name": host}
        if prefix:
            row["prefix"] = prefix
        for key in ("symptom_host", "probe_dst_ip", "peer_host"):
            row.pop(key, None)
        enrich_isp_symptom_params(row, ctx.failure, inventory, bgp)
        rows.append(row)
    return rows


def advertising_routers(ctx) -> list[str] | None:
    """Use loaded advertisements for validation, or None for role-based labs."""
    if not is_isp_scenario(ctx.scenario):
        return None
    bgp = loaded_inventory(ctx.net_env).get("bgp") or {}
    return sorted(
        {
            str(item["device"])
            for item in bgp.get("originated") or []
            if item.get("device")
        }
    )


def blackhole_target(ctx: InjectTargetContext) -> dict[str, str]:
    inventory = loaded_inventory(ctx.net_env)
    bgp_inv = inventory.get("bgp")
    if not isinstance(bgp_inv, dict) or not bgp_inv.get("rtbh"):
        _plan, bgp_inv = _compile_inventory(
            ctx.scenario, igp="ospf", bgp_mode="ebgp", rtbh=True
        )
    return isp_inject_params(ctx.failure, inventory, bgp_inv, rng=ctx.rng)


def invalid_route_target(
    failure_cls: type[Failure], ctx: InjectTargetContext
) -> dict[str, str]:
    inventory = loaded_inventory(ctx.net_env)
    bgp_inv = inventory.get("bgp")
    if not isinstance(bgp_inv, dict) or not bgp_inv.get("rpki"):
        isp_opts = ctx.isp_options or isp_protocol_for(failure_cls, {"rpki"})
        _plan, bgp_inv = _compile_inventory(
            ctx.scenario,
            igp=str(isp_opts.get("igp") or "ospf"),
            bgp_mode=str(isp_opts.get("bgp_mode") or "ebgp"),
            rpki=True,
        )
    return isp_inject_params(ctx.failure, inventory, bgp_inv, rng=ctx.rng)


def customer_session_target(
    failure_cls: type[Failure], ctx: InjectTargetContext
) -> dict[str, str]:
    bgp_inv = loaded_inventory(ctx.net_env).get("bgp")
    if not isinstance(bgp_inv, dict) or "customer_site" not in bgp_inv:
        isp_opts = ctx.isp_options or isp_protocol_for(failure_cls, {"bgp"})
        _plan, bgp_inv = _compile_inventory(
            ctx.scenario,
            igp=str(isp_opts.get("igp") or "ospf"),
            bgp_mode=str(isp_opts.get("bgp_mode") or "ebgp"),
        )
    return customer_route_session(bgp_inv)
