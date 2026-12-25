"""MikroTik RouterOS (vrnetlab) simple BGP lab.

Requires a locally built ``vrnetlab/mikrotik/routeros`` image tagged as
``IMAGE`` — MikroTik's licensing means the CHR disk image cannot be
redistributed or auto-built like the ``nika/*`` images. Machine setup, including
the reserved management interface, is shared in ``nika.net_env.utils.routeros``.
"""

from typing import ClassVar

from nika.net_env.base import ProbePath
from nika.net_env.simple_bgp import PC2_IP, ROUTERS, SimpleBGP
from nika.net_env.utils.routeros.common import (
    CONFIG_FILE_PATH,
    add_routeros_router,
    require_routeros_image,
)
from nika.net_env.vendor_validation import ROUTEROS_BGP_COMMAND
from nika.platforms.routeros.common import CLI_COMMAND
from nika.runtime.spec import NodeRole

# Real data-link count per router (router-to-router + router-to-pc).
CLAB_INTFS = 2

LINK_IFACE = "ether2"
PC_IFACE = "ether3"


def _build_startup_config(name: str, router: dict) -> str:
    # RouterOS auto-imports a file named exactly `config.auto.rsc` as soon as
    # vrnetlab FTPs it in (MikroTik's *.auto.rsc convention); the importer
    # wants terse, single-line commands, so this is authored directly in
    # that form.
    #
    # This targets RouterOS 7's BGP menu, which replaced ROS6's: there is no
    # implicit "default" instance, so one must be created explicitly with
    # its own `as=`/`router-id=`; `/routing bgp connection add` takes no
    # `router-id=` of its own (it comes from the instance); and
    # `/routing bgp network add` no longer exists — the PC-facing subnet is
    # advertised by redistributing connected routes instead.
    return "\n".join(
        [
            f"/system identity set name={name}",
            f"/ip address add address={router['link_ip']} interface={LINK_IFACE}",
            f"/ip address add address={router['pc_ip']} interface={PC_IFACE}",
            (
                "/routing bgp instance add name=default "
                f"as={router['as']} router-id={router['link_ip'].ip}"
            ),
            (
                "/routing bgp connection add name=to-peer instance=default "
                f"local.role=ebgp local.address={router['link_ip'].ip} "
                f"remote.address={router['peer_ip']} remote.as={router['peer_as']} "
                "output.redistribute=connected"
            ),
            "",
        ]
    )


class RouterOsSimpleBGP(SimpleBGP):
    VENDOR = "RouterOS"
    ROUTER_MODEL = "MikroTik RouterOS"
    ROUTING_MODELS = frozenset({"routeros-bgp"})
    BGP_ROUTERS = ROUTERS
    BGP_INTERFACE_MAP = {"eth1": LINK_IFACE, "eth2": PC_IFACE}
    BGP_PEERING_INTERFACE = LINK_IFACE
    BGP_CONFIG_PATH = CONFIG_FILE_PATH
    LAB_NAME: ClassVar[str] = "routeros_simple_bgp"
    # Nested QEMU boot is slower than XRd's native-container boot.
    VERIFY_MAX_WAIT_SEC = 600
    BGP_COMMAND = ROUTEROS_BGP_COMMAND
    INTERFACE_COMMAND = CLI_COMMAND.format(
        command=f"/interface print terse where name={LINK_IFACE} running=yes"
    )
    INTERFACE_TIMEOUT = 20

    def _add_router(self, router_name: str, router: dict, routing_parameters) -> None:
        from nika.net_env.synthesis.vendor_bgp import render_routeros_bgp_exports

        config = _build_startup_config(router_name, router)
        if routing_parameters is not None:
            config = render_routeros_bgp_exports(
                config, router_name, routing_parameters
            )
        add_routeros_router(
            self.require_lab(), router_name, config=config, data_interfaces=CLAB_INTFS
        )
        self.declare_machine(
            router_name,
            role=NodeRole.ROUTER,
            capabilities=("linux", "routeros", "bgp"),
        )

    def target_roles(self) -> dict[str, list[str]]:
        # Both routers redistribute connected routes, with no network statement.
        return {**super().target_roles(), "bgp_originators": []}

    @classmethod
    def default_probe_path(cls, *, topo_size: str = "s", **deploy_kwargs) -> ProbePath:
        # pc1 reaches pc2 across both routers and the eBGP session between them.
        return ProbePath(
            src_host="pc1",
            dst_ip=PC2_IP,
            dst_host="pc2",
            control_plane_host="router1",
            peer_host="pc2",
        )

    @classmethod
    def path_rate_limit_kbps(cls, device_profile: str | None) -> int | None:
        """Both routers always run RouterOS."""
        return super().path_rate_limit_kbps(device_profile or "routeros")

    def deploy(self):
        require_routeros_image()
        super().deploy()

    # RouterOS filters on running=yes and established=yes before printing.
    @staticmethod
    def interface_up(output: str) -> bool:
        return bool(output.strip())

    @staticmethod
    def bgp_established(output: str) -> bool:
        return bool(output.strip())
