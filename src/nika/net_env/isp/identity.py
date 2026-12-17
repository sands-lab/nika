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
