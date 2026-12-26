"""BGP session presets compiled onto routing plans."""

from nika.net_env.routing.bgp.config import (
    DEFAULT_BGP_MODE,
    SUPPORTED_BGP_MODES,
    BgpMode,
    normalize_bgp_mode,
)
from nika.net_env.routing.bgp.errors import (
    BgpCompileError,
    BgpConfigError,
    BgpError,
)
from nika.net_env.routing.bgp.frr import merge_frr_conf, render_bgp_frr_fragment
from nika.net_env.routing.bgp.plan import (
    BgpNodePlan,
    BgpOriginatedPrefix,
    BgpPlan,
    BgpSession,
    scope_igp_to_bgp_as,
)

__all__ = [
    "DEFAULT_BGP_MODE",
    "SUPPORTED_BGP_MODES",
    "BgpNodePlan",
    "BgpOriginatedPrefix",
    "BgpPlan",
    "BgpSession",
    "BgpMode",
    "BgpCompileError",
    "BgpConfigError",
    "BgpError",
    "scope_igp_to_bgp_as",
    "merge_frr_conf",
    "normalize_bgp_mode",
    "render_bgp_frr_fragment",
]
