"""FRR router platform constants, helpers, and fault operations."""

from __future__ import annotations

from nika.platforms.frr.common import (
    FRR_CONF,
    FRR_DIR,
    FRR_SAVE_COMMAND,
    bgp_neighbors_by_instance,
    frr_bgp_established_peers,
    frr_config_command,
    frr_rewrite_saved_configs,
    frr_save_config,
    parse_frr_isis_hello_authentication,
    router_lsa_origins,
)
from nika.platforms.frr.fault_ops import FAULT_OPS, FrrFaultOps

__all__ = [
    "FAULT_OPS",
    "FRR_CONF",
    "FRR_DIR",
    "FRR_SAVE_COMMAND",
    "FrrFaultOps",
    "bgp_neighbors_by_instance",
    "frr_bgp_established_peers",
    "frr_config_command",
    "frr_rewrite_saved_configs",
    "frr_save_config",
    "parse_frr_isis_hello_authentication",
    "router_lsa_origins",
]
