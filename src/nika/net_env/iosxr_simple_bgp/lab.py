"""IOS-XR (XRd Control Plane) simple BGP lab.

Requires the XRd Control Plane image manually loaded and tagged as
``IMAGE`` — Cisco's licensing means it cannot be built automatically
like the ``nika/*`` images.
"""

import re
from typing import ClassVar

from nika.net_env.simple_bgp import ROUTERS as BGP_PAIR
from nika.net_env.simple_bgp import SimpleBGP
from nika.net_env.utils.iosxr.common import (
    build_xr_interfaces_env,
    build_xr_startup_script,
    require_xrd_image,
)
from nika.net_env.vendor_validation import IOSXR_BGP_COMMAND
from nika.platforms.iosxr.common import (
    CONFIG_FILE_PATH,
    IMAGE,
    XR_ENTRYPOINT,
    XR_ZTP_DISABLE_ENV,
)
from nika.runtime.spec import NodeRole

LINK_IFACE = "GigabitEthernet0/0/0/0"
PC_IFACE = "GigabitEthernet0/0/0/1"

ROUTERS = {
    name: {**router, "network": router["pc_ip"].network}
    for name, router in BGP_PAIR.items()
}


def _build_startup_config(name: str, router: dict) -> str:
    return "\n".join(
        [
            f"hostname {name}",
            "!",
            f"interface {LINK_IFACE}",
            f" ipv4 address {router['link_ip']}",
            " no shutdown",
            "!",
            f"interface {PC_IFACE}",
            f" ipv4 address {router['pc_ip']}",
            " no shutdown",
            "!",
            "route-policy PASS",
            " pass",
            "end-policy",
            "!",
            f"router bgp {router['as']}",
            f" bgp router-id {router['link_ip'].ip}",
            " address-family ipv4 unicast",
            f"  network {router['network']}",
            " !",
            f" neighbor {router['peer_ip']}",
            f"  remote-as {router['peer_as']}",
            "  address-family ipv4 unicast",
            "   route-policy PASS in",
            "   route-policy PASS out",
            "  !",
            " !",
            "!",
            "end",
            "",
        ]
    )


class IosXrSimpleBGP(SimpleBGP):
    VENDOR = "IOS-XR"
    ROUTER_MODEL = "IOS-XR (XRd)"
    ROUTING_MODELS = frozenset({"iosxr-bgp"})
    BGP_ROUTERS = ROUTERS
    BGP_INTERFACE_MAP = {"eth0": LINK_IFACE, "eth1": PC_IFACE}
    BGP_PEERING_INTERFACE = LINK_IFACE
    BGP_CONFIG_PATH = CONFIG_FILE_PATH
    LAB_NAME: ClassVar[str] = "iosxr_simple_bgp"
    VERIFY_MAX_WAIT_SEC = 480
    BGP_COMMAND = IOSXR_BGP_COMMAND
    INTERFACE_COMMAND = "/pkg/bin/xr_cli 'show ip interface brief'"
    INTERFACE_TIMEOUT = 10

    def _add_router(self, router_name: str, router: dict, routing_parameters) -> None:
        from nika.net_env.synthesis.vendor_bgp import render_iosxr_bgp_exports

        machine = self.require_lab().new_machine(router_name, **{"image": IMAGE})
        self.declare_machine(
            router_name,
            role=NodeRole.ROUTER,
            capabilities=("linux", "iosxr", "bgp"),
        )
        machine.add_meta("privileged", True)
        machine.add_meta("entrypoint", XR_ENTRYPOINT)
        machine.add_meta("ipv6", True)
        machine.add_meta(
            "env",
            build_xr_interfaces_env(
                ("eth0", LINK_IFACE),
                ("eth1", PC_IFACE),
            ),
        )
        machine.add_meta("env", XR_ZTP_DISABLE_ENV)
        config = _build_startup_config(router_name, router)
        if routing_parameters is not None:
            config = render_iosxr_bgp_exports(config, router_name, routing_parameters)
        machine.create_file_from_string(config, CONFIG_FILE_PATH)
        self.require_lab().create_file_from_list(
            build_xr_startup_script(CONFIG_FILE_PATH, wait_iface=LINK_IFACE),
            f"{router_name}.startup",
        )

    def deploy(self):
        require_xrd_image(IMAGE)
        super().deploy()

    @staticmethod
    def interface_up(output: str) -> bool:
        return bool(re.search(rf"{re.escape(LINK_IFACE)}\s+\S+\s+Up\s+Up", output))

    @staticmethod
    def bgp_established(output: str) -> bool:
        return any(
            fields[-1].isdigit()
            for line in output.splitlines()
            if (fields := line.split())
        )
