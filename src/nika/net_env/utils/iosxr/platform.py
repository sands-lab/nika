"""IOS XR (XRd Control Plane) as a native router platform for Ethernet labs."""

from __future__ import annotations

import re
from ipaddress import IPv4Address, IPv4Interface

from nika.net_env.native_types import (
    NativeInterface,
    NativeRouterNode,
    NativeRouterPlatform,
    NativeRouterValidation,
)
from nika.net_env.utils.iosxr.frr import convert_frr_routers, retained_netlab_fragment
from nika.platforms.iosxr.common import (
    CONFIG_FILE_PATH,
    build_xr_config_command,
    iosxr_interface,
)
from nika.platforms.registry import require_platform
from nika.platforms.spec import DeviceProfile


def _check_deployable(env) -> None:
    from nika.net_env.utils.iosxr.common import require_xrd_image
    from nika.net_env.utils.native_admission import require_native_lab_memory
    from nika.platforms.iosxr.common import IMAGE

    require_xrd_image(IMAGE)
    routers = len(env.native_routers)
    require_native_lab_memory(
        f"{env.LAB_NAME} on IOS XR",
        routers=routers,
        per_router=require_platform(DeviceProfile.IOSXR).router_memory_bytes,
        hosts=len(env.lab.machines) - routers,
    )


def _linux_interface(native: str) -> str:
    """Invert :func:`iosxr_interface` for the data ports a plan names."""
    if match := re.fullmatch(r"GigabitEthernet0/0/0/(\d+)", native):
        return f"eth{match[1]}"
    raise ValueError(f"Unsupported IOS XR interface: {native!r}")


def _node(name: str, config: str) -> NativeRouterNode:
    from nika.validation.batfish.vendor_bgp import (
        vendor_addresses,
        vendor_ospf_interfaces,
    )

    areas = vendor_ospf_interfaces(name, config, "iosxr")
    interfaces, loopback = [], None
    for address, native in vendor_addresses(config, "iosxr"):
        ip = str(IPv4Interface(address).ip)
        if native == "Loopback0":
            loopback = ip
            continue
        area = areas.get(native)
        interfaces.append(
            NativeInterface(
                _linux_interface(native),
                ip,
                None if area is None else str(IPv4Address(area[0])),
            )
        )
    return NativeRouterNode(name, tuple(interfaces), loopback)


def _batfish_config(config: str, shutdown) -> str:
    from nika.validation.batfish.vendor_bgp import iosxr_batfish_config

    return iosxr_batfish_config(config, shutdown)


def _verify_contract(runtime, contract, plan):
    from nika.net_env.vendor_validation import verify_iosxr_contract

    return verify_iosxr_contract(runtime, contract, plan)


PLATFORM = NativeRouterPlatform(
    convert=convert_frr_routers,
    check_deployable=_check_deployable,
    validation=NativeRouterValidation(
        interface=iosxr_interface,
        batfish_config=_batfish_config,
        node=_node,
        verify_contract=_verify_contract,
        config_command=build_xr_config_command,
        route_inspection_command="/pkg/bin/xr_cli 'show route'",
        config_file=CONFIG_FILE_PATH,
        netlab_device="iosxr",
        netlab_retained=retained_netlab_fragment,
        netlab_retained_capability=(
            "XR eBGP multipath and open eBGP policy",
            "netlab's iosxr templates emit no BGP multipath and admit eBGP routes "
            "only through bgp unsafe-ebgp-policy",
        ),
    ),
)


def _bgp_peers():
    from nika.net_env.native_types import BgpPeerQuery
    from nika.net_env.vendor_validation import IOSXR_BGP_COMMAND
    from nika.platforms.iosxr.common import iosxr_bgp_established_peers

    return BgpPeerQuery(IOSXR_BGP_COMMAND, iosxr_bgp_established_peers)


IOSXR_OSPF_PROCESS = "/pkg/bin/xr_cli 'show ospf'"
IOSXR_OSPF_NEIGHBORS = "/pkg/bin/xr_cli 'show ospf neighbor'"
IOSXR_ROUTES = "/pkg/bin/xr_cli 'show route ipv4'"


def iosxr_ospf_running(output: str) -> bool:
    return "Routing Process" in output


def iosxr_ospf_full_count(output: str) -> int:
    """Count neighbor rows in FULL state of ``show ospf neighbor``."""
    return sum(1 for line in output.splitlines() if "FULL/" in line)


IOSXR_BGP_PEERS = _bgp_peers()
