"""Compile a BGP preset, then apply its optional policy profile."""

from __future__ import annotations

from nika.net_env.routing.bgp.config import (
    DEFAULT_BGP_MODE,
    BgpMode,
    normalize_bgp_mode,
)
from nika.net_env.routing.bgp.errors import BgpCompileError, BgpConfigError
from nika.net_env.routing.bgp.plan import (
    BgpPlan,
    compile_ebgp,
    compile_ibgp_rr,
    with_customer_site,
)
from nika.net_env.routing.igp.models import RoutingPlan


def compile_bgp_plan(
    routing_plan: RoutingPlan,
    mode: BgpMode | str | None = DEFAULT_BGP_MODE,
    *,
    rpki: bool = False,
    rtbh: bool = False,
    customer_site: bool = True,
) -> BgpPlan | None:
    """Build a BGP plan from a NIKA preset, or None when mode is none.

    ``rpki=True`` overlays the offline RPKI/ROV profile onto eBGP.
    ``rtbh=True`` overlays the RTBH community blackhole profile onto eBGP.
    ``customer_site`` adds a :class:`BgpCustomerSite` to plain eBGP plans
    (backends that cannot attach it pass False).
    """
    resolved = normalize_bgp_mode(mode)
    if rpki and rtbh:
        raise BgpConfigError(
            "RPKI and RTBH profiles are mutually exclusive.",
            topology=routing_plan.topology_name,
        )
    if (rpki or rtbh) and resolved != "ebgp":
        profile = "RPKI" if rpki else "RTBH"
        raise BgpConfigError(
            f"{profile} capability requires bgp_mode 'ebgp' (got {resolved!r}).",
            topology=routing_plan.topology_name,
        )
    if resolved == "none":
        return None
    if not routing_plan.nodes:
        raise BgpCompileError(
            "Cannot build BGP for an empty ISP plan.",
            topology=routing_plan.topology_name,
        )
    if resolved == "ibgp_rr":
        return compile_ibgp_rr(routing_plan)
    if resolved == "ebgp":
        plan = compile_ebgp(routing_plan)
        if rpki:
            from nika.net_env.isp.bgp.rpki_profile import apply_rpki_profile

            return apply_rpki_profile(plan)
        if rtbh:
            from nika.net_env.isp.bgp.rtbh_profile import apply_rtbh_profile

            return apply_rtbh_profile(plan)
        return with_customer_site(plan) if customer_site else plan
    raise BgpConfigError(f"Unsupported bgp_mode {resolved!r}.")
