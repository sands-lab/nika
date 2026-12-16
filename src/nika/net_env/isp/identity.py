"""ISP scenario identity helpers (topology-baked scenario IDs)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from nika.topology.catalog import ISP_TOPOLOGY_NAMES


def isp_scenario_id(topo: str) -> str:
    """Return the registry scenario ID for a topology name."""
    return f"isp_{topo}"


@dataclass(frozen=True)
class FixedProfile:
    topo: str
    profile: Literal["rtbh", "rpki"]
    class_name: str
    linux_pmtu: bool = False

    @property
    def scenario_id(self) -> str:
        return f"{isp_scenario_id(self.topo)}_ebgp_{self.profile}"


FIXED_PROFILES = (
    FixedProfile("abilene", "rtbh", "IspAbileneEbgpRtbh", linux_pmtu=True),
    FixedProfile("dfn-bwin", "rtbh", "IspDfnBwinEbgpRtbh"),
    FixedProfile("abilene", "rpki", "IspAbileneEbgpRpki", linux_pmtu=True),
    FixedProfile("geant", "rpki", "IspGeantEbgpRpki", linux_pmtu=True),
)

_BASE_TOPOLOGIES = {isp_scenario_id(name): name for name in ISP_TOPOLOGY_NAMES}
_SPECIAL_TOPOLOGIES = {spec.scenario_id: spec.topo for spec in FIXED_PROFILES}
ISP_NAMED_SPECIALS = frozenset(_SPECIAL_TOPOLOGIES)

# ISP deploy option keys (protocol stack, backend stack, topology, metrics).
ISP_PROTOCOL_KEYS = ("igp", "bgp_mode", "rpki")
ISP_STACK_KEYS = ("backend", "device_profile")
ISP_OPTION_KEYS = (*ISP_PROTOCOL_KEYS, *ISP_STACK_KEYS)
# Deploy option fields carried on benchmark rows and session scenario params.
ISP_DEPLOY_KEYS = ("topo", *ISP_OPTION_KEYS)
ISP_METRIC_KEYS = ("metric_strategy", "constant_metric")
# Net-env constructor kwargs restored from session scenario params; rpki is
# baked into the scenario and backend is resolved separately.
ISP_NET_ENV_PARAM_KEYS = (
    *(key for key in ISP_DEPLOY_KEYS if key not in ("rpki", "backend")),
    *ISP_METRIC_KEYS,
)


def is_isp_named_special(scenario: str) -> bool:
    return scenario in ISP_NAMED_SPECIALS


def is_isp_base_topology(scenario: str) -> bool:
    """True for ``isp_<topo>`` SNDlib/Topology Zoo scenarios (not named specials)."""
    return scenario in _BASE_TOPOLOGIES


def is_isp_scenario(scenario: str) -> bool:
    """True for any flattened ISP scenario (base topo or named special)."""
    return is_isp_base_topology(scenario) or is_isp_named_special(scenario)


def isp_topo_from_scenario(scenario: str) -> str:
    """Resolve the SNDlib topology name baked into an ISP scenario ID."""
    if scenario in _SPECIAL_TOPOLOGIES:
        return _SPECIAL_TOPOLOGIES[scenario]
    if scenario in _BASE_TOPOLOGIES:
        return _BASE_TOPOLOGIES[scenario]
    raise ValueError(f"Not an ISP scenario: {scenario!r}")


def list_isp_base_scenarios() -> tuple[str, ...]:
    return tuple(_BASE_TOPOLOGIES)


def topology_kwargs(scenario: str, size: str | None) -> dict[str, str]:
    return (
        {"topo_size": size}
        if size is not None and not is_isp_scenario(scenario)
        else {}
    )


def restore_keys(scenario: str) -> tuple[str, ...]:
    if is_isp_named_special(scenario):
        return ("device_profile",)
    if is_isp_base_topology(scenario):
        return tuple(key for key in ISP_NET_ENV_PARAM_KEYS if key != "topo")
    return ISP_NET_ENV_PARAM_KEYS


def recorded_topology(scenario: str, size: str | None, topo: str | None) -> dict:
    params: dict[str, str | None] = {"topo_size": size} if size is not None else {}
    if is_isp_scenario(scenario):
        params["topo"] = topo
    return params
