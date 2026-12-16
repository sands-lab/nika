"""ISP deploy options for benchmark cases."""

from __future__ import annotations

from typing import Any

from nika.net_env.isp.bgp.config import (
    ISP_BGP_MODES,
    normalize_bgp_mode,
)
from nika.net_env.isp.bgp.errors import BgpConfigError
from nika.net_env.isp.identity import (
    ISP_PROTOCOL_KEYS,
    ISP_STACK_KEYS,
    is_isp_named_special,
    is_isp_scenario,
    isp_topo_from_scenario,
)
from nika.net_env.isp.igp.config import SUPPORTED_IGPS
from nika.net_env.isp.profiles import (
    DEFAULT_BACKEND_FOR_ISP,
    default_device_profile,
    isp_stack_for_backend,
    normalize_device_profile,
    validate_backend_profile,
)
from nika.topology.catalog import isp_topology_size


def _parse_rpki(value: Any) -> bool | None:
    if value in (None, "", "-"):
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid rpki value {value!r}; expected true/false.")


def isp_config_for_failure(failure: str, failure_tags: set[str]) -> dict[str, Any]:
    """Pick ISP protocol options for ``failure`` (see ``isp_protocol_for``)."""
    from nika.failures.registry import get_failure_class
    from nika.net_env.isp.inject_targets import isp_protocol_for

    return isp_protocol_for(get_failure_class(failure), failure_tags)


def _resolve_stack(
    *,
    scenario: str,
    backend: Any,
    device_profile: Any,
) -> dict[str, str]:
    raw_backend = None if backend in (None, "", "-") else str(backend).strip().lower()
    raw_profile = (
        None
        if device_profile in (None, "", "-")
        else str(device_profile).strip().lower()
    )
    if is_isp_named_special(scenario):
        if raw_backend not in (None, DEFAULT_BACKEND_FOR_ISP):
            raise ValueError(
                f"Scenario {scenario!r} is Kathara-only; got backend={raw_backend!r}."
            )
        if raw_profile not in (None, "frr"):
            raise ValueError(
                f"Scenario {scenario!r} uses device_profile=frr; got {raw_profile!r}."
            )
        return isp_stack_for_backend(DEFAULT_BACKEND_FOR_ISP)

    resolved_backend = raw_backend or DEFAULT_BACKEND_FOR_ISP
    if raw_profile is None:
        resolved_profile = default_device_profile(resolved_backend)
    else:
        resolved_profile = normalize_device_profile(raw_profile)
    validate_backend_profile(resolved_backend, resolved_profile)
    return {"backend": resolved_backend, "device_profile": resolved_profile}


def _native_profile_option(
    scenario: str, provided: dict[str, Any]
) -> dict[str, str] | None:
    """Return ``{"device_profile": ...}`` for a router platform of a non-ISP lab.

    Environments that declare ``device_profiles`` accept one of them (on
    Kathara), and Containerlab-only environments one of their
    ``containerlab_device_profiles``, as their only deployment option.
    Returns ``None`` otherwise.
    """
    from nika.net_env.net_env_pool import (
        scenario_containerlab_device_profiles,
        scenario_device_profiles,
        scenario_supported_backends,
    )

    profile = provided["device_profile"]
    if profile is None or provided["topo"] is not None:
        return None
    if any(provided[key] is not None for key in ISP_PROTOCOL_KEYS):
        return None
    profile = profile.strip().lower()
    if profile in scenario_containerlab_device_profiles(scenario):
        if provided["backend"] not in (None, "containerlab"):
            raise ValueError(
                f"device_profile={profile!r} requires backend containerlab."
            )
        # Labs that also run on Kathara need the backend to select Containerlab.
        if "kathara" in scenario_supported_backends(scenario):
            return {"backend": "containerlab", "device_profile": profile}
        return {"device_profile": profile}
    if profile not in scenario_device_profiles(scenario):
        return None
    if provided["backend"] not in (None, "kathara"):
        raise ValueError(f"device_profile={profile!r} requires backend kathara.")
    return {"device_profile": profile}


def validate_and_resolve_isp_options(
    *,
    scenario: str,
    failure: str,
    failure_tags: set[str] | None = None,
    topo_size: str = "",
    topo: Any = None,
    igp: Any = None,
    bgp_mode: Any = None,
    rpki: Any = None,
    backend: Any = None,
    device_profile: Any = None,
) -> dict[str, Any] | None:
    """Validate ISP option fields; return resolved kwargs or ``None`` for non-ISP.

    Topology identity is the scenario ID. Base ``isp_<topo>`` accepts protocol
    options; named specials reject overrides. ``topo`` must not be supplied.
    """
    provided = {
        "topo": None if topo in (None, "", "-") else str(topo),
        "igp": None if igp in (None, "", "-") else str(igp),
        "bgp_mode": None if bgp_mode in (None, "", "-") else str(bgp_mode),
        "rpki": _parse_rpki(rpki),
        "backend": None if backend in (None, "", "-") else str(backend),
        "device_profile": (
            None if device_profile in (None, "", "-") else str(device_profile)
        ),
    }
    any_protocol = any(provided[key] is not None for key in ISP_PROTOCOL_KEYS)
    any_stack = any(provided[key] is not None for key in ISP_STACK_KEYS)
    topo_provided = provided["topo"] is not None

    if not is_isp_scenario(scenario):
        native = _native_profile_option(scenario, provided)
        if native is not None:
            return native
        if any_protocol or topo_provided or any_stack:
            raise ValueError(
                f"Scenario {scenario!r} does not accept topo/igp/bgp_mode/rpki/"
                f"backend/device_profile fields "
                f"(got topo={provided['topo']!r}, igp={provided['igp']!r}, "
                f"bgp_mode={provided['bgp_mode']!r}, rpki={provided['rpki']!r}, "
                f"backend={provided['backend']!r}, "
                f"device_profile={provided['device_profile']!r})."
            )
        return None

    if topo_provided:
        raise ValueError(
            f"Scenario {scenario!r} bakes topology into the scenario name; "
            f"omit topo (got {provided['topo']!r})."
        )

    baked_topo = isp_topo_from_scenario(scenario)
    expected_size = isp_topology_size(baked_topo)
    if topo_size and topo_size != expected_size:
        raise ValueError(
            f"Scenario {scenario!r} has fixed topo_size {expected_size!r}; "
            f"got {topo_size!r}."
        )

    stack = _resolve_stack(
        scenario=scenario,
        backend=provided["backend"],
        device_profile=provided["device_profile"],
    )

    if is_isp_named_special(scenario):
        if any_protocol:
            raise ValueError(
                f"Scenario {scenario!r} uses a fixed protocol profile; omit "
                f"igp/bgp_mode/rpki (got igp={provided['igp']!r}, "
                f"bgp_mode={provided['bgp_mode']!r}, rpki={provided['rpki']!r})."
            )
        return dict(stack)

    tags = failure_tags if failure_tags is not None else set()
    defaults = isp_config_for_failure(failure, tags)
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
        **stack,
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
    if resolved["bgp_mode"] not in ISP_BGP_MODES:
        raise ValueError(
            f"Invalid bgp_mode {resolved['bgp_mode']!r} for scenario "
            f"{scenario!r}; expected one of {ISP_BGP_MODES}."
        )
    return resolved
