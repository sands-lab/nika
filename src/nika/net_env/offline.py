"""Offline scenario instantiation helpers (without deploying a lab)."""

from __future__ import annotations

from nika.net_env.net_env_pool import (
    get_net_env_instance,
    resolve_scenario_backend,
    scenario_fixes_protocols,
    scenario_topology,
)
from nika.platforms.registry import DEFAULT_BACKEND


def load_offline_net_env(
    scenario: str,
    topo_size: str = "",
    *,
    topo: str | None = None,
    igp: str | None = None,
    bgp_mode: str | None = None,
    rpki: bool | None = None,
    backend: str | None = None,
    device_profile: str | None = None,
    rendered: bool = True,
):
    """Instantiate a scenario without deploying, for GT generation and migration.

    ``rendered=False`` keeps NIKA's own router rendering instead of the stored
    netlab configurations, for scenarios that store them.
    """
    kwargs: dict = {}
    # A catalog topology is part of the scenario ID and fixes the size.
    if scenario_topology(scenario) is None:
        if topo_size:
            kwargs["topo_size"] = topo_size
        if topo is not None:
            kwargs["topo"] = topo
    if not scenario_fixes_protocols(scenario):
        if igp is not None:
            kwargs["igp"] = igp
        if bgp_mode is not None:
            kwargs["bgp_mode"] = bgp_mode
        if rpki is not None:
            kwargs["rpki"] = bool(rpki)
    kwargs["backend"] = resolve_scenario_backend(
        scenario,
        backend=backend,
        default_when_ambiguous=DEFAULT_BACKEND,
    )
    if device_profile is not None:
        kwargs["device_profile"] = device_profile
    if not rendered:
        kwargs["rendered"] = False
    net_env = get_net_env_instance(scenario, **kwargs)
    if getattr(net_env, "lab", None) is not None:
        net_env.load_machines()
    return net_env


def load_session_offline_net_env(row: dict):
    """Offline scenario for a SessionStore row, matching its recorded variant.

    Passes the session's backend / device profile / RPKI so resource ids match
    the ground truth (e.g. Containerlab ``e1-1`` vs Kathara ``eth*`` names).
    """
    params = row.get("scenario_params") or {}
    return load_offline_net_env(
        str(row.get("scenario_name") or ""),
        str(row.get("scenario_topo_size") or params.get("topo_size") or ""),
        topo=params.get("topo"),
        igp=params.get("igp"),
        bgp_mode=params.get("bgp_mode"),
        rpki=params.get("rpki"),
        backend=params.get("backend"),
        device_profile=params.get("device_profile"),
    )
