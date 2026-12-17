"""SONiC-VS router platform constants, port mappers, and fault operations."""

from __future__ import annotations

from nika.platforms.sonic.common import (
    BOOT_TIMEOUT_SEC,
    CONFIG_DIR,
    HWSKU,
    HWSKU_DIR,
    IMAGE,
    KIND,
    PLATFORM,
    PORT_MTU,
    ROUTER_CPU_MILLIS,
    ROUTER_MEMORY_MIB,
    SONIC_KINDS,
    SONIC_MARKER,
    SOURCE_IMAGE,
    container_iface,
    sonic_capture_interface,
    sonic_port,
)
from nika.platforms.sonic.fault_ops import (
    FAULT_OPS,
    SonicFaultOps,
    parse_frr_isis_hello_authentication,
)

__all__ = [
    "BOOT_TIMEOUT_SEC",
    "CONFIG_DIR",
    "FAULT_OPS",
    "HWSKU",
    "HWSKU_DIR",
    "IMAGE",
    "KIND",
    "PLATFORM",
    "PORT_MTU",
    "ROUTER_CPU_MILLIS",
    "ROUTER_MEMORY_MIB",
    "SONIC_KINDS",
    "SONIC_MARKER",
    "SOURCE_IMAGE",
    "SonicFaultOps",
    "container_iface",
    "parse_frr_isis_hello_authentication",
    "sonic_capture_interface",
    "sonic_port",
]
