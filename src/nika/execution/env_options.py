"""Deploy-option validation and ISP/device-profile resolution for ``start_net_env``."""

from __future__ import annotations

from typing import Any

from nika.net_env.isp.identity import is_isp_base_topology, is_isp_named_special
from nika.net_env.isp.profiles import normalize_device_profile
from nika.net_env.isp.start_options import (
    resolve_isp_base_kwargs,
    resolve_named_special_kwargs,
)
from nika.net_env.net_env_pool import (
    resolve_scenario_backend,
    scenario_containerlab_device_profiles,
    scenario_device_profiles,
)


def _resolve_non_isp_kwargs(
    scenario: str,
    provided: dict[str, Any],
    *,
    device_profile: str | None,
    backend: str | None,
) -> dict[str, Any]:
    profile = (
        None
        if device_profile in (None, "", "-")
        else normalize_device_profile(device_profile)
    )
    native = scenario_device_profiles(scenario)
    containerlab = scenario_containerlab_device_profiles(scenario)
    if any(value is not None for value in provided.values()):
        raise ValueError(
            f"Scenario '{scenario}' does not accept --topo/--igp/"
            "--metric-strategy/--constant-metric/--bgp-mode/--rpki; those "
            "flags are only valid for ISP topology scenarios (e.g. isp_abilene)."
        )
    if (
        containerlab
        and resolve_scenario_backend(
            scenario, backend=backend, default_when_ambiguous="kathara"
        )
        == "containerlab"
    ):
        if profile not in (None, *containerlab):
            raise ValueError(
                f"Scenario '{scenario}' does not support device_profile="
                f"{profile!r}; supported: {', '.join(containerlab)}."
            )
        return {} if profile is None else {"device_profile": profile}
    if profile not in (None, "frr", *native):
        raise ValueError(
            f"Scenario '{scenario}' does not support device_profile="
            f"{profile!r}; supported: {', '.join(('frr', *native))}."
        )
    # Native profiles deploy on Kathara; frr keeps the scenario default.
    if profile in native:
        resolve_scenario_backend(scenario, backend=backend or "kathara")
        if (backend or "kathara") != "kathara":
            raise ValueError(f"device_profile={profile!r} requires Kathara")
        return {"device_profile": profile}
    return {}


def resolve_isp_kwargs(
    scenario: str,
    *,
    topo: str | None,
    igp: str | None,
    metric_strategy: str | None,
    constant_metric: int | None,
    bgp_mode: str | None,
    rpki: bool | None = None,
    device_profile: str | None = None,
    backend: str | None = None,
) -> dict[str, Any]:
    """Validate ISP flags; return kwargs for ``get_net_env_instance``."""
    provided = {
        "topo": topo,
        "igp": igp,
        "metric_strategy": metric_strategy,
        "constant_metric": constant_metric,
        "bgp_mode": bgp_mode,
        "rpki": rpki,
    }
    if is_isp_named_special(scenario):
        return resolve_named_special_kwargs(scenario, provided, device_profile)
    if not is_isp_base_topology(scenario):
        return _resolve_non_isp_kwargs(
            scenario, provided, device_profile=device_profile, backend=backend
        )
    return resolve_isp_base_kwargs(
        scenario,
        topo=topo,
        igp=igp,
        metric_strategy=metric_strategy,
        constant_metric=constant_metric,
        bgp_mode=bgp_mode,
        rpki=rpki,
        device_profile=device_profile,
        backend=backend,
    )
