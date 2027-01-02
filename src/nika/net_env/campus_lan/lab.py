"""Campus LAN fabric with DHCP, DNS, and load-balanced HTTP services."""

from __future__ import annotations

import re
from collections import deque
from ipaddress import IPv4Interface
from typing import ClassVar, Literal

from nika.net_env.base import LinkTargets, ProbePath
from nika.net_env.native_env import NativeRouterEnv
from nika.net_env.synthesis.design import RoutingDesign
from nika.runtime.shared.cpu_pin import pin_single_cpu

_ADDRESS = re.compile(r"ip addr add (\S+) dev (\S+)")


class CampusLan(NativeRouterEnv):
    routing_design: RoutingDesign
    web_urls: list[str]
    dns_servers: list[str]
    ROUTING_PARAMETER_KINDS = frozenset({"ospf_costs"})
    LAB_NAME: ClassVar[str] = "campus_lan"
    LINK_TARGETS = LinkTargets(detach_excluded_prefixes=("backend_web_",))
    PROBE_PEERS = {
        "pc_1_1_1_1": "pc_2_1_1_1",
        "pc_2_1_1_1": "pc_1_1_1_1",
    }
    # ``/`` streams 256 KiB over 800 ms on a single-threaded backend; ``/small``
    # checks HTTP reachability without queueing behind rotated mesh batches.
    PINGMESH_HTTP_PATHS: ClassVar[dict[str, str]] = {
        "load_balancer": "/small",
        "web_server_0": "/small",
        "web_server_1": "/small",
        "web_server_2": "/small",
        "web_server_3": "/small",
    }
    RECEIVER_PROBE = "download"
    # Deploys the netlab configurations stored under rendered/.
    STORES_RENDERED_CONFIGS = True
    TOPO_LEVEL = "medium"
    # The web servers build their catalog under 0.5 CPU before NGINX starts.
    VERIFY_MAX_WAIT_SEC = 300
    # Distribution and server gateways bridge access ports and relay DHCP;
    # XRd Control Plane cannot route a bridged interface, so they stay FRR.
    # RouterOS routes bridged interfaces and relays DHCP, so it also runs them.
    NATIVE_PROFILE_ROLES = {
        "iosxr": frozenset({"core"}),
        "routeros": frozenset({"core", "distribution", "server_gateway"}),
    }
    NATIVE_PROFILE_SIZES = {"routeros": ("s",)}

    def __init__(
        self,
        topo_size: Literal["s", "m", "l"] = "s",
        routing_parameters: dict | None = None,
        device_profile: str | None = None,
        rendered: bool = True,
        **kwargs,
    ):
        from nika.net_env.campus_lan.lab_dhcp import build_campus
        from nika.net_env.synthesis.parameters import apply_routing_parameters

        super().__init__(**kwargs)
        self.topo_size = topo_size
        self.routing_design, self.web_urls, self.dns_servers = build_campus(
            self, topo_size
        )
        self.load_machines()
        self.desc = (
            "An enterprise hierarchical network using OSPF with multiple areas, built from three core routers, distribution routers, and bridged access switches. "
            "User hosts sit in subnets of the form 10.<core>.<dist>.0/24, obtain their IP configuration via DHCP (with dist-layer DHCP relay to a central DHCP server), "
            "and reach a server farm in 10.200.0.0/24 that hosts a DNS server for the local zone, several web servers (web0.local…web3.local), "
            "and an Nginx HTTP load balancer published as web99.local, which load-balances requests to three backend web servers. "
            "PC users browse web0-web3.local and web99.local throughout the day. "
            "The teaching-lab PCs are the hosts in the 10.2.<dist>.0/24 access blocks behind router_core_2; every few minutes each of them refreshes "
            "its software catalog from the campus software repository on web0.local: it downloads https://web0.local/packages/catalog.txt "
            "over HTTPS (trusted through the campus CA) with gzip content encoding and expects the complete catalog within a few seconds. "
            "Note that by design the backend web servers should not be directly accessible from the hosts: "
            "the load balancer's second interface (20.200.0.1/24) is a private link to its backends, answers only on the load balancer itself, "
            "and is not advertised to the rest of the network. "
            "All infrastructure and server networks are advertised by FRR OSPF so that hosts can resolve and access the web services end-to-end."
        )
        apply_routing_parameters(self, routing_parameters)
        self.apply_device_profile(device_profile)
        if rendered and routing_parameters is None:
            from nika.net_env.synthesis.rendered import use_rendered_configs

            use_rendered_configs(self)

    def deploy(self) -> None:
        super().deploy()
        # Run NGINX and diagnostic commands on one CPU, chosen from the lab
        # name so that concurrent labs spread over the cores. Kathara sets the
        # quota at creation but does not expose CPU affinity.
        pin_single_cpu(self.get_runtime(), "load_balancer", seed=self.name or "")

    def post_deploy(self) -> None:
        from nika.net_env.utils.archive_jobs import prepare_archive_jobs

        prepare_archive_jobs(self.get_runtime(), self.target_roles()["hosts"])

    def seal_baseline(self) -> None:
        super().seal_baseline()
        self.get_runtime().exec("dhcp_server", "rm -f /var/lib/dhcp/dhcpd.leases~")

    def router_roles(self) -> dict[str, list[str]]:
        roles = {"core": [], "distribution": [], "server_gateway": []}
        for name in self.routers:
            if name.startswith("router_core_"):
                roles["core"].append(name)
            elif name.startswith("router_dist_"):
                roles["distribution"].append(name)
            else:
                roles["server_gateway"].append(name)
        return roles

    def _router_queries(self):
        from nika.net_env.campus_lan.verify import CORE_ROUTER, FRR_QUERIES

        profile = self.native_routers.get(CORE_ROUTER)
        if profile == "routeros":
            from nika.net_env.campus_lan.verify import DIST_ROUTER_DHCP
            from nika.net_env.utils.routeros.platform import routeros_campus_queries

            return routeros_campus_queries(
                FRR_QUERIES,
                gateways=self.native_routers.get(DIST_ROUTER_DHCP) == "routeros",
            )
        if profile != "iosxr":
            return FRR_QUERIES
        from dataclasses import replace

        from nika.net_env.utils.iosxr import platform

        return replace(
            FRR_QUERIES,
            ospf_process=platform.IOSXR_OSPF_PROCESS,
            ospf_running=platform.iosxr_ospf_running,
            ospf_neighbors=platform.IOSXR_OSPF_NEIGHBORS,
            ospf_full_count=platform.iosxr_ospf_full_count,
        )

    def link_probe_target(self, ctx):
        return {
            "host_name": ctx.host0,
            "intf_name": "eth0",
            "probe_dst_ip": "10.200.0.3",
            "observer_device": ctx.host0,
        }

    def link_attachment_target(self, ctx, *, detach):
        if not detach:
            return None
        from nika.net_env.targets import prefer_named

        # LB backends are off the default ICMP probe path to web0.local.
        pool = list(ctx.servers.get("web") or ctx.roles.get("web") or [])
        host = prefer_named(pool, "web_server_0", ctx.web0 or ctx.host0)
        return {"host_name": host, "intf_name": "eth0"}

    def forwarding_probe_target(self, ctx, destination):
        # Replies from the web service cross the access switch port facing the PC.
        from nika.topology.inventory import (
            iter_link_termination_points,
            parse_endpoint,
        )

        forwarding = set(ctx.routers) | set(ctx.switches)
        for _, tps in iter_link_termination_points(self):
            ends = [parse_endpoint(str(tp)) for tp in tps]
            if any(node == ctx.host0 for node, _ in ends):
                ports = [(node, intf) for node, intf in ends if node in forwarding]
                if ports:
                    node, intf = ctx.rng.choice(ports)
                    return {
                        "forwarding_device": node,
                        "intf_name": intf,
                        "observer_device": ctx.host0,
                    }
        return None

    def path_mtu_egress(self, rng, routers, interfaces):
        from nika.net_env.targets import first_iface

        preferred = [n for n in routers if "router_core" in n or "router_dist" in n]
        host = rng.choice(preferred or routers)
        return host, first_iface(interfaces.get(host) or [], "eth0")

    def target_roles(self) -> dict[str, list[str]]:
        hosts = list(self.hosts or [])
        pcs = [h for h in hosts if h.startswith("pc_")] or hosts
        return {
            **super().target_roles(),
            "hosts": pcs,
            "host1_pool": pcs,
            "web": pcs,
            "attacker_pool": pcs,
        }

    def business_workload(self):
        from nika.net_env.campus_lan.workload import build_workload

        return build_workload(
            list(self.hosts or []), self.frr_routers(), self.router_rate_limit_kbps()
        )

    @classmethod
    def default_probe_path(cls, *, topo_size: str = "s", **deploy_kwargs) -> ProbePath:
        return ProbePath(
            src_host="pc_1_1_1_1",
            dst_ip="10.200.0.3",
            http_url="http://web0.local/",
            http_name_url="http://web0.local/",
            control_plane_host="router_dist_1_1",
            peer_host="pc_2_1_1_1",
        )

    @classmethod
    def tls_ca_pem(cls) -> tuple[bytes, bytes]:
        from nika.config import pkg_path

        return (
            pkg_path("net_env/campus_lan/campus-ca.crt").read_bytes(),
            pkg_path("net_env/campus_lan/campus-ca.key").read_bytes(),
        )

    def web_tier_capability(self):
        from nika.net_env.campus_lan.capabilities import CampusWebTierAdapter

        return CampusWebTierAdapter()

    def dhcp_capability(self):
        from nika.net_env.campus_lan.capabilities import CampusDhcpAdapter

        return CampusDhcpAdapter()

    def startup_verify_lab(self) -> dict:
        from nika.net_env.campus_lan.verify import verify_campus_lan_lab_startup

        return verify_campus_lan_lab_startup(
            self.get_runtime(),
            scenario_name=self.LAB_NAME,
            queries=self._router_queries(),
        )

    def verify_lab(self) -> dict:
        from nika.net_env.campus_lan.verify import verify_campus_lan_lab

        return verify_campus_lan_lab(
            self.get_runtime(),
            scenario_name=self.LAB_NAME,
            queries=self._router_queries(),
        )

    def link_symptom_targets(self, node: str, intf: str) -> dict[str, str] | None:
        """Observer and destination whose path crosses the link at ``node:intf``.

        A server link is probed at the server's own address; a link on a PC's
        shortest paths to the web server from that PC; any other
        router-to-router link at the far router's address on it, from the PC
        nearer the other router.
        """
        link = self._link_of(node, intf)
        if link is None:
            return None
        ends = set(link.machines)
        path = self.default_probe_path()
        # The default service is on the web farm. Only it and the faulted
        # endpoints need address lookup, even in a campus with 128 PCs.
        web = self.servers["web"]
        addresses = self._startup_addresses(ends.union(web))
        target = next(
            (name for name in web if path.dst_ip in addresses[name].values()),
            None,
        )
        pcs = sorted(h for h in self.hosts or () if h.startswith("pc_"))
        if target is None or not pcs:
            return None

        graph = self._machine_graph()

        def hops(src: str, *, cut: bool = False) -> dict[str, int]:
            seen, queue = {src: 0}, deque([src])
            while queue:
                here = queue.popleft()
                for there in graph[here]:
                    if there in seen or (cut and here in ends and there in ends):
                        continue
                    seen[there] = seen[here] + 1
                    queue.append(there)
            return seen

        # Links are undirected. Two walks from the service give every PC's
        # shortest distance with and without the faulted link.
        normal, detour = hops(target), hops(target, cut=True)

        def crosses(src: str) -> bool:
            return src not in detour or detour[src] > normal[src]

        if crosses(path.src_host):
            return None
        routers = set(self.routers or ())
        hosts = [end for end in sorted(ends) if end not in routers and end not in pcs]
        # Probe the faulted host's own address, or the host across the port.
        if node in hosts and intf in addresses.get(node, {}):
            server, address = node, addresses[node][intf]
        else:
            server = next((h for h in hosts if addresses.get(h)), None)
            address = next(iter(addresses[server].values())) if server else None
        if server and address:
            # A host behind another host (a load balancer's backend) is reached
            # from its neighbor there, its gateway first. The others are reached
            # from the default web server: a statically addressed observer, as
            # a DHCP client loses its address while the DHCP server's link is
            # down.
            others = sorted(
                (h for h in hosts if h != server),
                key=lambda h: len(addresses.get(h, {})) < 2,
            )
            observer = others[0] if others else target
            if observer == server:
                observer = path.src_host
            return {"observer_device": observer, "probe_dst_ip": address}
        for pc in pcs:
            if crosses(pc) and path.dst_ip is not None:
                return {"observer_device": pc, "probe_dst_ip": path.dst_ip}
        if len(ends) != 2 or not ends <= routers:
            return None
        first, second = sorted(ends)
        distance = {end: hops(end) for end in ends}
        for near, far in ((first, second), (second, first)):
            address = next(
                (
                    a
                    for name, a in addresses.get(far, {}).items()
                    if self._link_of(far, name) == link
                ),
                None,
            )
            if address is None:
                continue
            for pc in pcs:
                if distance[near].get(pc, 1 << 30) < distance[far].get(pc, 1 << 30):
                    return {"observer_device": pc, "probe_dst_ip": address}
        return None

    def _machine_graph(self) -> dict[str, set[str]]:
        lab = self.require_lab()
        graph: dict[str, set[str]] = {name: set() for name in lab.machines}
        for machine in lab.machines.values():
            for iface in machine.interfaces.values():
                graph[machine.name] |= set(iface.link.machines) - {machine.name}
        return graph

    def _link_of(self, node: str, intf: str):
        match = re.fullmatch(r"eth(\d+)", intf)
        machine = self.require_lab().machines.get(node)
        iface = machine.interfaces.get(int(match[1])) if machine and match else None
        return iface.link if iface is not None else None

    def _startup_addresses(self, nodes: set[str]) -> dict[str, dict[str, str]]:
        """Interface addresses from each machine's startup, before conversion."""
        found: dict[str, dict[str, str]] = {}
        for name in nodes:
            path = f"{name}.startup"
            if name in self.native_sources:
                text = self.native_sources[name][1]
            elif self.require_lab().fs.exists(path):
                text = self.require_lab().fs.readtext(path)
            else:
                text = ""
            found[name] = {
                dev: str(IPv4Interface(cidr).ip) for cidr, dev in _ADDRESS.findall(text)
            }
        return found
