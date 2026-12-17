"""IOS XR (XRd) router platform constants, parsers, and fault operations."""

from __future__ import annotations

from nika.platforms.iosxr.common import (
    CLI_COMMAND,
    CONFIG_FILE_PATH,
    IMAGE,
    ROUTER_CPU_MILLIS,
    ROUTER_MEMORY_MIB,
    XR_ENTRYPOINT,
    XR_ZTP_DISABLE_ENV,
    XRD_MEMORY,
    BgpPeerSummary,
    bgp_networks,
    build_xr_config_command,
    build_xr_file_command,
    container_interface,
    iosxr_bgp_established_peers,
    iosxr_bgp_prefix_paths,
    iosxr_bgp_table_prefixes,
    iosxr_capture_interface,
    iosxr_interface,
    parse_iosxr_bgp_summary,
    rewrite_router_bgp_asn,
)
from nika.platforms.iosxr.fault_ops import FAULT_OPS, FRAG_FILTER_ACL, IosxrFaultOps

__all__ = [
    "BgpPeerSummary",
    "CLI_COMMAND",
    "CONFIG_FILE_PATH",
    "FAULT_OPS",
    "FRAG_FILTER_ACL",
    "IMAGE",
    "IosxrFaultOps",
    "ROUTER_CPU_MILLIS",
    "ROUTER_MEMORY_MIB",
    "XRD_MEMORY",
    "XR_ENTRYPOINT",
    "XR_ZTP_DISABLE_ENV",
    "bgp_networks",
    "build_xr_config_command",
    "build_xr_file_command",
    "container_interface",
    "iosxr_bgp_established_peers",
    "iosxr_bgp_prefix_paths",
    "iosxr_bgp_table_prefixes",
    "iosxr_capture_interface",
    "iosxr_interface",
    "parse_iosxr_bgp_summary",
    "rewrite_router_bgp_asn",
]
