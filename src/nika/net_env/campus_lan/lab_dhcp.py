"""Build the campus fabric, its routing design and service startup files."""

from __future__ import annotations

import textwrap
from collections import defaultdict
from ipaddress import IPv4Network
from itertools import combinations
from pathlib import Path
from typing import Literal

from Kathara.model.Lab import Lab
from Kathara.model.Machine import Machine

from nika.config import pkg_path
from nika.net_env.base import NetworkEnvBase
from nika.net_env.synthesis.design import RoutingDesign
from nika.net_env.utils.download_object import download_object_commands
from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
from nika.runtime.spec import NodeRole

_CAMPUS = Path(__file__).parent
_OSPF = pkg_path("net_env/utils/kathara/ospf")
_WEB = pkg_path("net_env/utils/kathara/web")
_BRIDGE = ("brctl addbr br0", "ip link set br0 up")
# CPU budget of the campus load balancer in every trial.
LOAD_BALANCER_CPUS = 0.08

FRR_BASE_TEMPLATE = """
!
! FRRouting configuration file
!
!
!  OSPF CONFIGURATION
!
router ospf
 router-id {router_id}
 {ospf_networks}
!
!
log file /var/log/frr/frr.log
"""


class _Fabric:
    """Collect startup commands in port order as Kathara assigns interfaces."""

    def __init__(self, env: NetworkEnvBase):
        self.env = env
        self.lab = Lab(env.LAB_NAME)
        self.design = RoutingDesign()
        self.commands: dict[str, list[str]] = defaultdict(list)
        self.ospf: dict[str, list[str]] = defaultdict(list)
        self.subnets = IPv4Network("172.16.0.0/16").subnets(new_prefix=31)

    def machine(
        self,
        name: str,
        role: NodeRole,
        *capabilities: str,
        image: str = "base",
        service: str | None = None,
    ) -> str:
        self.lab.new_machine(name, image=nika_image(image), cpus=0.5, mem="256m")
        self.env.declare_machine(
            name,
            role=role,
            capabilities=("linux", *capabilities),
            service_type=service,
            reachability_target=role in (NodeRole.HOST, NodeRole.SERVICE),
        )
        return name

    def router(self, name: str) -> str:
        self.design.router(name)
        return self.machine(name, NodeRole.ROUTER, "frr", "ospf", image="frr")

    def attach(self, name: str, link: str) -> str:
        _, interface = self.lab.connect_machine_to_link(name, link)
        return f"eth{interface.num}"

    def routed_link(self, left: str, right: str, area: int) -> None:
        """Assign one /31 per link. The first routed IP is the OSPF router ID."""
        link = f"{left}_{right}"
        subnet = next(self.subnets)
        for name, ip in zip((left, right), subnet.hosts(), strict=True):
            port = self.attach(name, link)
            router = self.design.routers[name]
            if not router.router_id:
                router.router_id = str(ip)
            self.commands[name].append(router.add_interface(port, f"{ip}/31", link))
            self.ospf[name].append(router.add_ospf_network(subnet, area))

    def gateway(self, name: str, subnet: IPv4Network, area: int) -> None:
        router = self.design.routers[name]
        self.ospf[name].append(router.add_ospf_network(subnet, area))
        self.commands[name].append(
            router.add_interface("br0", f"{subnet[1]}/{subnet.prefixlen}", None)
        )

    def bridge_link(self, bridge: str, peer: str) -> str:
        link = f"{bridge}_{peer}"
        port = self.attach(bridge, link)
        self.commands[bridge].append(f"brctl addif br0 {port}")
        return self.attach(peer, link)

    def host_address(
        self, name: str, port: str, network: IPv4Network, index: int
    ) -> str:
        ip = network[index]
        self.commands[name].extend(
            [
                f"ip addr add {ip}/{network.prefixlen} dev {port}",
                f"ip route add default via {network[1]} dev {port}",
            ]
        )
        return str(ip)

    def startup(self, name: str, *commands: str) -> None:
        self.lab.create_file_from_list(
            [*self.commands[name], *commands], f"{name}.startup"
        )

    def write_routers(self) -> None:
        daemons = (_OSPF / "daemons").read_text()
        vtysh = (_OSPF / "vtysh.conf").read_text()
        for name, router in self.design.routers.items():
            machine = self.lab.machines[name]
            machine.create_file_from_string(daemons, "/etc/frr/daemons")
            machine.create_file_from_string(vtysh, "/etc/frr/vtysh.conf")
            config = FRR_BASE_TEMPLATE.format(
                router_id=router.router_id, ospf_networks="\n ".join(self.ospf[name])
            )
            machine.create_file_from_string(config, "/etc/frr/frr.conf")
            self.startup(name, "service frr start")


def build_campus(
    env: NetworkEnvBase, topo_size: Literal["s", "m", "l"]
) -> tuple[RoutingDesign, list[str], list[str]]:
    fabric = _Fabric(env)
    env.lab = fabric.lab
    env.name = env.LAB_NAME

    # Each size uses the same fan-out at distribution, access and PC layers.
    ports = range(1, {"s": 1, "m": 2, "l": 4}[topo_size] + 1)
    cores = [fabric.router(f"router_core_{i}") for i in range(1, 4)]
    branches = []
    switches = []
    hosts = []
    for i, core in enumerate(cores[:2], 1):
        for j in ports:
            dist = fabric.router(f"router_dist_{i}_{j}")
            branches.append((core, dist, IPv4Network(f"10.{i}.{j}.0/24")))
            for k in ports:
                switch = fabric.machine(f"switch_access_{i}_{j}_{k}", NodeRole.SWITCH)
                switches.append((dist, switch))
                for n in ports:
                    pc = fabric.machine(
                        f"pc_{i}_{j}_{k}_{n}", NodeRole.HOST, "dhcp_client"
                    )
                    hosts.append((switch, pc))

    dns = fabric.machine("dns_server", NodeRole.SERVICE, "dns", service="dns")
    web = [
        fabric.machine(
            f"web_server_{i}", NodeRole.SERVICE, "http", image="nginx", service="web"
        )
        for i in range(4)
    ]
    lb = fabric.machine(
        "load_balancer",
        NodeRole.SERVICE,
        "http",
        "load_balancer",
        image="nginx",
        service="load_balancer",
    )
    backends = [
        fabric.machine(f"backend_web_{i}", NodeRole.SERVER, "http") for i in range(3)
    ]
    dhcp = fabric.machine("dhcp_server", NodeRole.SERVICE, "dhcp", service="dhcp")
    gateway = fabric.router("server_access_router")

    # Link order fixes interface numbers, /31 addresses and router IDs.
    for left, right in combinations(cores, 2):
        fabric.routed_link(left, right, area=0)
    for core, dist, _ in branches:
        fabric.routed_link(core, dist, area=1)
        fabric.commands[dist].extend(_BRIDGE)
    for dist, switch in switches:
        port = fabric.bridge_link(dist, switch)
        fabric.commands[switch].extend((*_BRIDGE, f"brctl addif br0 {port}"))
    for _, dist, subnet in branches:
        fabric.gateway(dist, subnet, area=1)
    for switch, pc in hosts:
        fabric.bridge_link(switch, pc)

    farm = IPv4Network("10.200.0.0/24")
    fabric.commands[gateway].extend(_BRIDGE)
    fabric.gateway(gateway, farm, area=0)
    addresses = {}
    for index, server in enumerate([dns, *web, lb, dhcp], 2):
        port = fabric.bridge_link(gateway, server)
        addresses[server] = fabric.host_address(server, port, farm, index)
    for _, dist, _ in branches:
        fabric.commands[dist].append(f"dhcrelay  -i br0 -i eth0 {addresses[dhcp]}")

    # The private backend network is not advertised into OSPF.
    private = IPv4Network("20.200.0.0/24")
    port = fabric.attach(lb, "lb_backend_link")
    fabric.commands[lb].append(
        f"ip addr add {private[1]}/{private.prefixlen} dev {port}"
    )
    for index, backend in enumerate(backends, 2):
        port = fabric.attach(backend, "lb_backend_link")
        fabric.host_address(backend, port, private, index)
    fabric.routed_link(cores[2], gateway, area=0)

    fabric.write_routers()
    for _, switch in switches:
        fabric.startup(switch)
    ca = (_CAMPUS / "campus-ca.crt").read_text()
    for _, pc in hosts:
        env.lab.machines[pc].create_file_from_string(
            ca, "/usr/local/share/ca-certificates/campus-ca.crt"
        )
        fabric.startup(
            pc,
            "update-ca-certificates",
            "printf 'timeout 1;\nretry 1;\n' >> /etc/dhcp/dhclient.conf",
            "dhclient -d eth0",
        )

    records = {f"web{i}": addresses[name] for i, name in enumerate(web)}
    records["web99"] = addresses[lb]
    _configure_dns(env.lab.machines[dns], addresses[dns], records)
    fabric.startup(dns, "systemctl start named")
    _configure_http(fabric, web, backends)
    _configure_dhcp(
        env.lab.machines[dhcp], addresses[dns], [subnet for _, _, subnet in branches]
    )
    fabric.startup(dhcp, "systemctl start isc-dhcp-server")
    env.lab.machines[lb].create_file_from_path(
        str(_CAMPUS / "nginx.conf"), "/etc/nginx/nginx.conf"
    )
    # Every campus LB serves from the same small CPU budget at normal priority.
    env.lab.machines[lb].add_meta("cpus", LOAD_BALANCER_CPUS)
    fabric.startup(lb, "/usr/sbin/nginx")

    web_urls = [f"http://{record}.local" for record in records]
    return fabric.design, web_urls, [addresses[dns]]


def _configure_dns(machine: Machine, ip: str, records: dict[str, str]) -> None:
    zone_name = "local"
    ns_name = "ns1"
    name_config = textwrap.dedent(
        f"""\
        options {{
            directory "/var/cache/bind";
            listen-on port 53 {{ any; }};
            allow-query     {{ any; }};
            recursion no;
        }};

        zone "{zone_name}" IN {{
            type master;
            file "/etc/bind/db.{zone_name}";
        }};"""
    )
    machine.create_file_from_string(name_config, "/etc/bind/named.conf")

    basic_bind_conf = textwrap.dedent(f"""\
                        $TTL 1H
                        @   IN  SOA {ns_name}.{zone_name}. admin.{zone_name}. (
                                2025111101 ; Serial
                                1H         ; Refresh
                                15M        ; Retry
                                1W         ; Expire
                                1D )       ; Minimum

                            IN  NS  {ns_name}.{zone_name}.
                        {ns_name} IN  A   {ip}\

    """)
    for host, address in records.items():
        basic_bind_conf += f"{host} IN  A  {address}\n"
    machine.create_file_from_string(basic_bind_conf, f"/etc/bind/db.{zone_name}")


def _configure_http(fabric: _Fabric, web: list[str], backends: list[str]) -> None:
    server = (_WEB / "web_server.py").read_text()
    service = (_WEB / "web_server.service").read_text()
    behind_nginx = service.replace(
        "[Service]", "[Service]\nEnvironment=WEB_HOST=127.0.0.1 WEB_PORT=8000"
    )
    repository = {
        "/etc/nginx/nginx.conf": (_CAMPUS / "web.conf").read_text(),
        "/usr/local/bin/package-catalog.py": (_WEB / "package_catalog.py").read_text(),
        "/etc/ssl/certs/campus-repository.crt": (
            _CAMPUS / "campus-repository.crt"
        ).read_text(),
        "/etc/ssl/private/campus-repository.key": (
            _CAMPUS / "campus-repository.key"
        ).read_text(),
    }
    for name in [*web, *backends]:
        machine = fabric.lab.machines[name]
        machine.create_file_from_string(server, "web_server.py")
        machine.create_file_from_string(
            behind_nginx if name in web else service,
            "/etc/systemd/system/web_server.service",
        )
        if name in web:
            for destination, content in repository.items():
                machine.create_file_from_string(content, destination)
            fabric.commands[name].extend(
                [
                    "python3 /usr/local/bin/package-catalog.py",
                    *download_object_commands("/var/www"),
                    "service nginx start",
                ]
            )
        fabric.startup(
            name,
            "systemctl daemon-reload",
            "systemctl enable web_server",
            "systemctl start web_server",
        )


def _configure_dhcp(machine: Machine, dns: str, subnets: list[IPv4Network]) -> None:
    dhcp_config = textwrap.dedent("""\
        default-lease-time 30;
        max-lease-time 60;
        authoritative;
    """)
    for dist_network in subnets:
        dhcp_config += textwrap.dedent(
            f"""\
            subnet {dist_network.network_address} netmask {dist_network.netmask} {{
                range {dist_network.network_address + 10} {dist_network.network_address + 100};
                option routers {dist_network.network_address + 1};
                option domain-name-servers {dns};
            }}
        """
        )
    dhcp_config += textwrap.dedent("""\
        subnet 10.200.0.0 netmask 255.255.255.0 {
        # pass
        }
    """)
    machine.create_file_from_string(dhcp_config, "/etc/dhcp/dhcpd.conf")
    # attach to eth0
    machine.create_file_from_string(
        textwrap.dedent("""\
        INTERFACESv4="eth0"
        DHCPDv4_CONF=/etc/dhcp/dhcpd.conf
        DHCPDv4_PID=/var/run/dhcpd.pid
        """),
        "/etc/default/isc-dhcp-server",
    )
