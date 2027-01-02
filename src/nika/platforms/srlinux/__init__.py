"""Nokia SR Linux router platform constants, helpers, and fault operations."""

from __future__ import annotations

from nika.platforms.srlinux.common import (
    ROUTER_CPU_MILLIS,
    ROUTER_MEMORY_MIB,
    SRL_IMAGE,
    SRL_KINDS,
    SRL_PASSWORD,
    SRL_TYPE,
    srl_align_saved_configs,
    srl_bgp_prefix_paths,
    srl_e1_name,
    srl_instance,
    srl_json,
    srl_linux_intf,
    srl_subif,
)
from nika.platforms.srlinux.fault_ops import (
    FAULT_OPS,
    SrLinuxFaultOps,
    parse_srl_isis_hello_authentication,
)

__all__ = [
    "FAULT_OPS",
    "ROUTER_CPU_MILLIS",
    "ROUTER_MEMORY_MIB",
    "SRL_IMAGE",
    "SRL_KINDS",
    "SRL_PASSWORD",
    "SRL_TYPE",
    "SrLinuxFaultOps",
    "parse_srl_isis_hello_authentication",
    "srl_align_saved_configs",
    "srl_bgp_prefix_paths",
    "srl_e1_name",
    "srl_instance",
    "srl_json",
    "srl_linux_intf",
    "srl_subif",
]
