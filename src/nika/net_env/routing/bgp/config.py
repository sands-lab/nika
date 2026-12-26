"""BGP mode configuration."""

from __future__ import annotations

from typing import Literal

from nika.net_env.routing.bgp.errors import BgpConfigError

BgpMode = Literal["none", "ibgp_rr", "ebgp"]

# Public ``bgp_mode`` values (benchmark YAML / API). Use named RPKI scenarios
# for ROV overlays rather than a separate rpki flag.
SUPPORTED_BGP_MODES: tuple[BgpMode, ...] = (
    "none",
    "ibgp_rr",
    "ebgp",
)
DEFAULT_BGP_MODE: BgpMode = "none"

# Preset constants (NIKA policy — not derived from SNDlib).
IBGP_ASN = 65000
EBGP_BASE_ASN = 65001


def normalize_bgp_mode(raw: str | None) -> BgpMode:
    if raw is None:
        return DEFAULT_BGP_MODE
    for mode in SUPPORTED_BGP_MODES:
        if raw == mode:
            return mode
    raise BgpConfigError(
        f"Unsupported bgp_mode {raw!r}; expected one of {SUPPORTED_BGP_MODES}."
    )
