"""Validate fixed and configurable ISP startup profiles."""

from __future__ import annotations

from typing import Any

from nika.net_env.isp.bgp.config import normalize_bgp_mode
from nika.net_env.isp.bgp.errors import BgpConfigError
from nika.net_env.isp.igp.config import (
    DEFAULT_CONSTANT_METRIC,
    DEFAULT_IGP,
    DEFAULT_METRIC_STRATEGY,
    SUPPORTED_IGPS,
    SUPPORTED_METRIC_STRATEGIES,
)
from nika.net_env.isp.profiles import (
    DEFAULT_BACKEND_FOR_ISP,
    default_device_profile,
    normalize_device_profile,
    validate_backend_profile,
)
from nika.net_env.net_env_pool import resolve_scenario_backend


def resolve_named_special_kwargs(
    scenario: str,
    provided: dict[str, Any],
    device_profile: str | None,
) -> dict[str, Any]:
    # Release rows may repeat the fixed FRR default.
    if device_profile not in (None, "", "-", "frr"):
        provided = {**provided, "device_profile": device_profile}
    conflicts = [f"{k}={v!r}" for k, v in provided.items() if v is not None]
    if conflicts:
        raise ValueError(
            f"Scenario '{scenario}' uses a fixed protocol profile; omit "
            "--topo/--igp/--metric-strategy/--constant-metric/--bgp-mode/"
            f"--rpki/--device-profile (got {', '.join(conflicts)})."
        )
    return {}


def resolve_isp_base_kwargs(
    scenario: str,
    *,
    topo: str | None,
    igp: str | None,
    metric_strategy: str | None,
    constant_metric: int | None,
    bgp_mode: str | None,
    rpki: bool | None,
    device_profile: str | None,
    backend: str | None,
) -> dict[str, Any]:
    if topo is not None:
        raise ValueError(
            f"Scenario '{scenario}' bakes topology into the scenario name; omit --topo."
        )
    if rpki:
        raise ValueError(
            "RPKI requires a named scenario "
            "(isp_abilene_ebgp_rpki or isp_geant_ebgp_rpki); omit --rpki."
        )

    resolved_backend = resolve_scenario_backend(
        scenario,
        backend=backend,
        default_when_ambiguous=DEFAULT_BACKEND_FOR_ISP,
    )
    resolved_igp = igp if igp is not None else DEFAULT_IGP
    resolved_strategy = (
        metric_strategy if metric_strategy is not None else DEFAULT_METRIC_STRATEGY
    )
    resolved_metric = (
        constant_metric if constant_metric is not None else DEFAULT_CONSTANT_METRIC
    )
    try:
        resolved_bgp = normalize_bgp_mode(bgp_mode)
    except BgpConfigError as exc:
        raise ValueError(str(exc)) from exc
    if resolved_igp not in SUPPORTED_IGPS:
        raise ValueError(
            f"Unsupported IGP {resolved_igp!r}; expected one of {SUPPORTED_IGPS}."
        )
    if resolved_strategy not in SUPPORTED_METRIC_STRATEGIES:
        raise ValueError(
            f"Unsupported metric strategy {resolved_strategy!r}; "
            f"expected one of {SUPPORTED_METRIC_STRATEGIES}."
        )
    if resolved_metric < 1:
        raise ValueError(f"constant_metric must be >= 1, got {resolved_metric}.")

    resolved_profile = (
        default_device_profile(resolved_backend)
        if device_profile is None
        else normalize_device_profile(device_profile)
    )
    validate_backend_profile(resolved_backend, resolved_profile)
    return {
        "igp": resolved_igp,
        "metric_strategy": resolved_strategy,
        "constant_metric": resolved_metric,
        "bgp_mode": resolved_bgp,
        "rpki": False,
        "device_profile": resolved_profile,
    }
