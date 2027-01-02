"""Inventory-backed BGP fault targets for ISP deployments."""

from __future__ import annotations

import random
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from nika.net_env.isp.inject_targets import (
    bgp_prefix_symptom_targets,
    business_originated,
    customer_route_session,
    hijack_speaker_and_prefix,
    isp_protocol_for,
    originated_prefix_for_device,
    originator_target,
    router_target,
    rpki_leaker_device,
    rtbh_leaker_device,
    rtbh_symptom_targets,
)
from nika.net_env.targets import loaded_inventory

if TYPE_CHECKING:
    from nika.net_env.targets import InjectTargetContext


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
    from nika.net_env.routing.igp import IgpConfig, compile_routing_plan

    routing_plan = compile_routing_plan(
        IgpConfig(topology=isp_topo_from_scenario(scenario), igp=igp)  # type: ignore[arg-type]
    )
    bgp = compile_bgp_plan(
        routing_plan,
        bgp_mode,
        rpki=rpki,
        rtbh=rtbh,
        customer_site=backend != "containerlab" or device_profile == "sonic",
    )
    assert bgp is not None
    return routing_plan, bgp.inventory


def _originator_inventory(
    ctx: InjectTargetContext,
    required_protocols: Mapping[str, Any] | None = None,
) -> tuple[dict, dict]:
    """Return ``(inventory, bgp_inventory)`` with BGP originators for an ISP scenario.

    Uses the loaded scenario inventory when it has originated prefixes, else
    compiles the ISP plan from ``ctx.deploy_options`` (or ``required_protocols``).
    """
    inventory = loaded_inventory(ctx.net_env)
    bgp_inv = inventory.get("bgp")
    if not isinstance(bgp_inv, dict) or not bgp_inv.get("originated"):
        isp_opts = ctx.deploy_options or isp_protocol_for(required_protocols, {"bgp"})
        routing_plan, bgp_inv = _compile_inventory(
            ctx.scenario,
            igp=str(isp_opts.get("igp") or "ospf"),
            bgp_mode=str(isp_opts.get("bgp_mode") or "ebgp"),
            rpki=bool(isp_opts.get("rpki")),
            backend=isp_opts.get("backend"),
            device_profile=isp_opts.get("device_profile"),
        )
        inventory = dict(routing_plan.inventory)
        inventory["bgp"] = bgp_inv
    return inventory, bgp_inv


def advertisement_target(
    ctx: InjectTargetContext,
    required_protocols: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Select a business prefix and its originator for an inventory-backed lab."""
    _inventory, bgp = _originator_inventory(ctx, required_protocols)
    host = originator_target(bgp, ctx.rng)
    out: dict[str, str] = {"host_name": host}
    prefix = originated_prefix_for_device(bgp, host)
    if prefix:
        out["prefix"] = prefix
    return out


def advertisement_options(
    ctx: InjectTargetContext,
    base: dict[str, str],
    required_protocols: Mapping[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Pair each originated business prefix with its own probe."""
    inventory, bgp = _originator_inventory(ctx, required_protocols)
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
        if prefix:
            extra = bgp_prefix_symptom_targets(inventory, bgp, host, prefix)
            for key, value in extra.items():
                row.setdefault(key, value)
        rows.append(row)
    return rows


def blackhole_target(ctx: InjectTargetContext) -> dict[str, str]:
    inventory = loaded_inventory(ctx.net_env)
    bgp_inv = inventory.get("bgp")
    if not isinstance(bgp_inv, dict) or not bgp_inv.get("rtbh"):
        _plan, bgp_inv = _compile_inventory(
            ctx.scenario, igp="ospf", bgp_mode="ebgp", rtbh=True
        )
    return {"host_name": rtbh_leaker_device(bgp_inv)}


def invalid_route_target(
    ctx: InjectTargetContext,
    required_protocols: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    inventory = loaded_inventory(ctx.net_env)
    bgp_inv = inventory.get("bgp")
    if not isinstance(bgp_inv, dict) or not bgp_inv.get("rpki"):
        isp_opts = ctx.deploy_options or isp_protocol_for(required_protocols, {"rpki"})
        _plan, bgp_inv = _compile_inventory(
            ctx.scenario,
            igp=str(isp_opts.get("igp") or "ospf"),
            bgp_mode=str(isp_opts.get("bgp_mode") or "ebgp"),
            rpki=True,
        )
    return {"host_name": rpki_leaker_device(bgp_inv)}


def customer_session_target(
    ctx: InjectTargetContext,
    required_protocols: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    bgp_inv = loaded_inventory(ctx.net_env).get("bgp")
    if not isinstance(bgp_inv, dict) or "customer_site" not in bgp_inv:
        isp_opts = ctx.deploy_options or isp_protocol_for(required_protocols, {"bgp"})
        _plan, bgp_inv = _compile_inventory(
            ctx.scenario,
            igp=str(isp_opts.get("igp") or "ospf"),
            bgp_mode=str(isp_opts.get("bgp_mode") or "ebgp"),
        )
    return customer_route_session(bgp_inv)


class IspBgpAdapter:
    """IspBgpCapability implementation backed by an ISP scenario's compiled inventory."""

    def __init__(self, env: Any) -> None:
        self._env = env

    @property
    def inventory(self) -> Mapping[str, Any]:
        return self._env.inventory

    @property
    def bgp_inventory(self) -> Mapping[str, Any] | None:
        bgp = self._env.inventory.get("bgp")
        return bgp if isinstance(bgp, Mapping) else None

    def business_originated(self) -> list[Mapping[str, Any]]:
        return business_originated(self.bgp_inventory)

    def router_target(self, rng: random.Random) -> str:
        return router_target(self._env.inventory, rng)

    def originator_target(self, rng: random.Random) -> str:
        return originator_target(self.bgp_inventory, rng)

    def originated_prefix_for(self, router_device: str) -> str | None:
        return originated_prefix_for_device(self.bgp_inventory, router_device)

    def hijack_speaker_and_prefix(self) -> tuple[str, str]:
        return hijack_speaker_and_prefix(self.bgp_inventory)

    def rtbh_symptom_targets(self, router_device: str) -> dict[str, str]:
        return rtbh_symptom_targets(self.bgp_inventory, router_device)

    def bgp_prefix_symptom_targets(
        self, router_device: str, prefix: str
    ) -> dict[str, str]:
        return bgp_prefix_symptom_targets(
            self._env.inventory, self.bgp_inventory, router_device, prefix
        )

    def advertisement_target(
        self,
        ctx: InjectTargetContext,
        required_protocols: Mapping[str, Any] | None = None,
    ) -> dict[str, str]:
        return advertisement_target(ctx, required_protocols=required_protocols)

    def advertisement_options(
        self,
        ctx: InjectTargetContext,
        base: dict[str, str],
        required_protocols: Mapping[str, Any] | None = None,
    ) -> list[dict[str, str]]:
        return advertisement_options(ctx, base, required_protocols=required_protocols)

    def advertising_routers(self) -> list[str]:
        bgp = self.bgp_inventory or {}
        return sorted(
            {
                str(item["device"])
                for item in bgp.get("originated") or []
                if item.get("device")
            }
        )

    def blackhole_target(self, ctx: InjectTargetContext) -> dict[str, str]:
        return blackhole_target(ctx)

    def invalid_route_target(
        self,
        ctx: InjectTargetContext,
        required_protocols: Mapping[str, Any] | None = None,
    ) -> dict[str, str]:
        return invalid_route_target(ctx, required_protocols=required_protocols)

    def customer_session_target(
        self,
        ctx: InjectTargetContext,
        required_protocols: Mapping[str, Any] | None = None,
    ) -> dict[str, str]:
        return customer_session_target(ctx, required_protocols=required_protocols)
