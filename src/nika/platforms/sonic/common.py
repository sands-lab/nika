"""SONiC-VS platform constants and port-name mappers."""

from __future__ import annotations

import re

# The mirror preserves the filesystem of SONiC 202505 build 1238524.
IMAGE = "docker-sonic-vs:202505-1238524"
SOURCE_IMAGE = (
    "ghcr.io/zhihao1998/docker-sonic-vs"
    "@sha256:1f8b1410814ec2040dbeb8f6c8e39dfe411b0f0afa9d7544fd428b24c5680138"
)

KIND = "sonic-vs"
SONIC_KINDS = frozenset({KIND})
PLATFORM = "x86_64-kvm_x86_64-r0"
HWSKU = "Force10-S6000"
HWSKU_DIR = f"/usr/share/sonic/device/{PLATFORM}/{HWSKU}"
# Read-only bind of the node's generated files.
CONFIG_DIR = "/etc/sonic/startup"
PORT_MTU = 9100
# Memory one SONiC router needs, with headroom: Firecracker lab images of the
# SNDlib ISPs on SONiC use 2.4-2.9 GiB for 10-11 routers and as many hosts.
ROUTER_MEMORY_MIB = 256
# CPU one SONiC router needs, millicores, with headroom. isp_pdh's 11 routers
# idle near 0.3 cores and hold 2.5-3.5 cores after a short start spike.
ROUTER_CPU_MILLIS = 250
BOOT_TIMEOUT_SEC = 900
SONIC_MARKER = "/usr/local/bin/sonic-cfggen"

_CONTAINER_IFACE = re.compile(r"eth([1-9][0-9]*)")
_PORT = re.compile(r"Ethernet(0|[1-9][0-9]*)")


def sonic_port(container_iface_name: str) -> str:
    """Map container data interface ``eth{k}`` to SONiC port ``Ethernet{4(k-1)}``."""
    match = _CONTAINER_IFACE.fullmatch(container_iface_name)
    if not match:
        raise ValueError(f"Not a SONiC-VS data interface: {container_iface_name!r}")
    return f"Ethernet{4 * (int(match[1]) - 1)}"


def container_iface(port: str) -> str:
    """Invert :func:`sonic_port`."""
    match = _PORT.fullmatch(port)
    if not match or int(match[1]) % 4:
        raise ValueError(f"Not a SONiC-VS port: {port!r}")
    return f"eth{int(match[1]) // 4 + 1}"


def sonic_capture_interface(_net_env: object, _device: str, interface: str) -> str:
    """Map SONiC port names (``EthernetN``) to container data interfaces (``ethK``)."""
    if _PORT.fullmatch(interface):
        return container_iface(interface)
    return interface
