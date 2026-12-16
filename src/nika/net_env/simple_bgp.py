"""Shared two-router eBGP topology, host workload and verification."""

import ipaddress
from abc import ABC, abstractmethod
from typing import ClassVar

from Kathara.model.Lab import Lab

from nika.net_env.base import NetworkEnvBase
from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
from nika.net_env.utils.pair_workload import DATA_SET_STARTUP, build_pair_workload
from nika.net_env.verify import build_lab_verify_result
from nika.probes.collection import (
    VerifyCommand,
    collect_verify_commands,
    ping_command,
)
from nika.probes.exec import (
    default_route_via,
    exec_or_empty,
    host_has_ipv4,
    nodes_deployed,
)
from nika.probes.network import ping_ok
from nika.runtime.spec import NodeRole

ROUTERS = {
    "router1": {
        "as": 1,
        "link_ip": ipaddress.ip_interface("193.10.11.1/24"),
        "peer_ip": ipaddress.ip_address("193.10.11.2"),
        "peer_as": 2,
        "pc_ip": ipaddress.ip_interface("195.11.14.1/24"),
    },
    "router2": {
        "as": 2,
        "link_ip": ipaddress.ip_interface("193.10.11.2/24"),
        "peer_ip": ipaddress.ip_address("193.10.11.1"),
        "peer_as": 1,
        "pc_ip": ipaddress.ip_interface("200.1.1.1/24"),
    },
}


PC1_IP = str(ROUTERS["router1"]["pc_ip"].network[2])
PC2_IP = str(ROUTERS["router2"]["pc_ip"].network[2])
GATEWAY = str(ROUTERS["router1"]["pc_ip"].ip)


class SimpleBGP(NetworkEnvBase, ABC):
    """Two directly peered routers with one client subnet on each side."""

    LAB_NAME: ClassVar[str]

    ROUTING_PARAMETER_KINDS = frozenset({"bgp_exports"})
    VERIFY_RETRY_DELAY_SEC = 10
    TOPO_LEVEL = "easy"

    VENDOR: str
    ROUTER_MODEL: str
    BGP_ROUTERS: dict
    BGP_INTERFACE_MAP: dict[str, str]
    BGP_COMMAND: str
    INTERFACE_COMMAND: str
    INTERFACE_TIMEOUT: int

    def __init__(self, *, routing_parameters=None, **kwargs):
        super().__init__(**kwargs)
        self.lab = Lab(self.LAB_NAME)
        self.name = self.LAB_NAME
        self.desc = (
            f"A simple BGP network with two {self.ROUTER_MODEL} routers and two pcs. "
            "The pcs replicate data sets to each other over HTTP, and pc1 keeps "
            "web sessions to pc2."
        )
        if routing_parameters is not None:
            from nika.net_env.synthesis.parameters import RoutingParameters

            solved = RoutingParameters.model_validate(routing_parameters)
            if any(
                policy.node not in self.BGP_ROUTERS for policy in solved.bgp_exports
            ):
                raise ValueError(f"Unknown solved {self.VENDOR} node")

        for name, router in self.BGP_ROUTERS.items():
            self._add_router(name, router, routing_parameters)
        for host in ("pc1", "pc2"):
            self.lab.new_machine(host, image=nika_image("base"))
            self.declare_machine(
                host,
                role=NodeRole.HOST,
                capabilities=("linux",),
                reachability_target=True,
            )
        for router in ROUTERS:
            self.lab.connect_machine_to_link(router, "A")
        for router, host, address, link in (
            ("router1", "pc1", PC1_IP, "B"),
            ("router2", "pc2", PC2_IP, "C"),
        ):
            self.lab.connect_machine_to_link(router, link)
            self.lab.connect_machine_to_link(host, link)
            gateway = ROUTERS[router]["pc_ip"]
            self.lab.create_file_from_string(
                f"ip addr add {address}/{gateway.network.prefixlen} dev eth0\n"
                f"ip route add default via {gateway.ip} dev eth0\n"
                f"{DATA_SET_STARTUP}\n",
                f"{host}.startup",
            )
        self.load_machines()

    @abstractmethod
    def _add_router(
        self, router_name: str, router: dict, routing_parameters
    ) -> None: ...

    def business_workload(self):
        # The data interfaces follow the inter-router link and client link order.
        transit, to_client = self.BGP_INTERFACE_MAP
        return build_pair_workload(
            ("pc1", PC1_IP),
            ("pc2", PC2_IP),
            (("pc1", "eth0"), ("router1", transit), ("router2", to_client)),
            rate_limit_kbps=self.router_rate_limit_kbps(),
        )

    def bgp_origin_prefixes(self):
        return {str(router["pc_ip"].network): name for name, router in ROUTERS.items()}

    @staticmethod
    @abstractmethod
    def interface_up(output: str) -> bool: ...

    @staticmethod
    @abstractmethod
    def bgp_established(output: str) -> bool: ...

    def startup_verify_lab(self) -> dict:
        return self._verify(full=False)

    def verify_lab(self) -> dict:
        return self._verify(full=True)

    def _verify(self, *, full: bool) -> dict:
        commands = [
            VerifyCommand("router1", self.BGP_COMMAND),
            VerifyCommand("pc1", ping_command(GATEWAY), 15),
            VerifyCommand("pc1", ping_command(PC2_IP), 15),
        ]
        if full:
            commands.extend(
                VerifyCommand(router, self.INTERFACE_COMMAND, self.INTERFACE_TIMEOUT)
                for router in ROUTERS
            )
            commands.extend(
                VerifyCommand(pc, "ip -4 -o addr show dev eth0", 10)
                for pc in ("pc1", "pc2")
            )
            commands.append(VerifyCommand("pc1", "ip route show default", 10))
        runtime = collect_verify_commands(self.get_runtime(), commands)
        checks = {"nodes_deployed": nodes_deployed(runtime, (*ROUTERS, "pc1", "pc2"))}
        if full:
            for router in ROUTERS:
                checks[f"{router}_iface_up"] = self.interface_up(
                    exec_or_empty(runtime, router, self.INTERFACE_COMMAND)
                )
        checks["router1_bgp_established"] = self.bgp_established(
            exec_or_empty(runtime, "router1", self.BGP_COMMAND, timeout=20)
        )
        if full:
            checks["pc1_ipv4"] = host_has_ipv4(runtime, "pc1", PC1_IP)
            checks["pc2_ipv4"] = host_has_ipv4(runtime, "pc2", PC2_IP)
            checks["pc1_default_route"] = default_route_via(runtime, "pc1", GATEWAY)
        # XRd can establish BGP well before it sends the first UPDATE.
        checks["pc1_gateway_reachable"] = ping_ok(runtime, "pc1", GATEWAY)
        checks["pc1_to_pc2_reachable"] = ping_ok(runtime, "pc1", PC2_IP)
        return runtime.finish(
            build_lab_verify_result(
                scenario_name=self.LAB_NAME,
                verified=all(checks.values()),
                checks=checks,
            )
        )
