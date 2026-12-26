"""Task options of the ISP scenarios."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from nika.net_env.deploy_options import PROTOCOL_KEYS, provided_options
from nika.net_env.routing.bgp.config import normalize_bgp_mode
from nika.net_env.routing.bgp.errors import BgpConfigError
from nika.net_env.routing.igp.config import SUPPORTED_IGPS
from nika.platforms.registry import (
    DEFAULT_BACKEND,
    default_device_profile,
    default_stack,
    normalize_device_profile,
    validate_backend_profile,
)
from nika.topology.catalog import isp_topology_size


def isp_config_for_failure(
    required_protocols: Mapping[str, Any] | None, failure_tags: set[str]
) -> dict[str, Any]:
    """Pick protocol options from declared protocol needs (see ``isp_protocol_for``)."""
    from nika.net_env.isp.inject_targets import isp_protocol_for

    return isp_protocol_for(required_protocols, failure_tags)


def _require_topology(
    scenario: str, topo: str, topo_size: str, provided: dict[str, Any]
) -> None:
    """The scenario ID fixes the graph, so neither name nor size may differ."""
    if provided["topo"] is not None:
        raise ValueError(
            f"Scenario {scenario!r} bakes topology into the scenario name; "
            f"omit topo (got {provided['topo']!r})."
        )
    expected_size = isp_topology_size(topo)
    if topo_size and topo_size != expected_size:
        raise ValueError(
            f"Scenario {scenario!r} has fixed topo_size {expected_size!r}; "
            f"got {topo_size!r}."
        )


def resolve_fixed_profile_options(
    scenario: str, topo: str, topo_size: str, options: dict[str, Any]
) -> dict[str, Any]:
    """Resolve the options of a named RPKI/RTBH scenario, which rejects overrides."""
    provided = provided_options(options)
    _require_topology(scenario, topo, topo_size, provided)
    backend, profile = (
        None if provided[key] is None else provided[key].strip().lower()
        for key in ("backend", "device_profile")
    )
    if backend not in (None, DEFAULT_BACKEND):
        raise ValueError(
            f"Scenario {scenario!r} is Kathara-only; got backend={backend!r}."
        )
    if profile not in (None, "frr"):
        raise ValueError(
            f"Scenario {scenario!r} uses device_profile=frr; got {profile!r}."
        )
    if any(provided[key] is not None for key in PROTOCOL_KEYS):
        raise ValueError(
            f"Scenario {scenario!r} uses a fixed protocol profile; omit "
            f"igp/bgp_mode/rpki (got igp={provided['igp']!r}, "
            f"bgp_mode={provided['bgp_mode']!r}, rpki={provided['rpki']!r})."
        )
    return default_stack(DEFAULT_BACKEND)


def resolve_base_options(
    scenario: str,
    topo: str,
    topo_size: str,
    options: dict[str, Any],
    *,
    failure: str,
    failure_tags: set[str],
    required_protocols: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve the options of a base topology; unset protocols follow the failure."""
    provided = provided_options(options)
    _require_topology(scenario, topo, topo_size, provided)
    backend = (provided["backend"] or DEFAULT_BACKEND).strip().lower()
    profile = (
        default_device_profile(backend)
        if provided["device_profile"] is None
        else normalize_device_profile(provided["device_profile"])
    )
    validate_backend_profile(backend, profile)

    defaults = isp_config_for_failure(required_protocols, failure_tags)
    if defaults.get("rpki"):
        raise ValueError(
            f"Failure {failure!r} requires a named RPKI scenario "
            f"(isp_abilene_ebgp_rpki or isp_geant_ebgp_rpki), not {scenario!r}."
        )

    resolved = {
        "igp": provided["igp"] if provided["igp"] is not None else defaults["igp"],
        "bgp_mode": (
            provided["bgp_mode"]
            if provided["bgp_mode"] is not None
            else str(defaults["bgp_mode"])
        ),
        "rpki": bool(
            provided["rpki"]
            if provided["rpki"] is not None
            else defaults.get("rpki", False)
        ),
        "backend": str(backend),
        "device_profile": str(profile),
    }
    if resolved["rpki"]:
        raise ValueError(
            f"rpki=true is only valid on named RPKI scenarios; use "
            f"isp_abilene_ebgp_rpki or isp_geant_ebgp_rpki (not {scenario!r})."
        )
    if resolved["igp"] not in SUPPORTED_IGPS:
        raise ValueError(
            f"Invalid igp {resolved['igp']!r} for scenario {scenario!r}; "
            f"expected one of {SUPPORTED_IGPS}."
        )
    try:
        resolved["bgp_mode"] = normalize_bgp_mode(resolved["bgp_mode"])
    except BgpConfigError as exc:
        raise ValueError(str(exc)) from exc
    return resolved
