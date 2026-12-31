"""Enterprise Branch VPN / WAN: hub-and-spoke overlay over provider underlay."""

from __future__ import annotations

import re
from ipaddress import IPv4Interface, IPv4Network
from typing import ClassVar, cast

from Kathara.model.Lab import Lab

from nika.net_env.base import LinkTargets, ProbePath
from nika.net_env.enterprise_branch.addressing import (
    VRF_TABLE,
    edge_name_for,
    isp_name_for,
    lan_edge_ip,
    lan_host_ip,
    nat_public_ip,
)
from nika.net_env.enterprise_branch.frr_config import (
    EdgeRuntime,
    HostRuntime,
    IspRuntime,
    write_edge_configs,
    write_isp_configs,
)
from nika.net_env.enterprise_branch.scenario import UNDERLAY_ONE_WAY_DELAY_MS
from nika.net_env.enterprise_branch.topology import (
    HTTP_LARGE_OBJECT_MB,
    HTTP_SMALL_OBJECT_KB,
    LOCAL_ONLY_ROLES,
    MAX_OVERLAY_RTT_MS,
    OVERLAY_ROLES,
    PUBLIC_SERVICE_GATEWAY,
    PUBLIC_SERVICE_HOST,
    PUBLIC_SERVICE_IP,
    PUBLIC_SERVICE_PREFIXLEN,
    SCALE,
    SYNC_OBJECT,
    SYNC_OBJECT_MB,
    BuiltTunnel,
    DscpRemarkTarget,
    HijackTarget,
    TopoSize,
    TopoSpec,
    TunnelSpec,
    bgp_hijack_targets,
    build_topo_spec,
    dscp_remark_inject_targets,
    hub_iface_for,
    overlay_be_kbit,
    overlay_qos_for,
    primary_hq_peer_targets,
    remote_advertised_prefixes_for_spoke,
)
from nika.net_env.enterprise_branch.wireguard import load_key_pairs
from nika.net_env.native_env import NativeRouterEnv
from nika.net_env.probe_intent import ProbeIntent
from nika.net_env.synthesis.configuration import apply_routing_configs
from nika.net_env.synthesis.design import RoutingDesign
from nika.net_env.utils.download_object import download_object_commands
from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
from nika.net_env.utils.static_http import static_http_commands
from nika.runtime.spec import NodeRole

__all__ = [
    "ARCHIVE_ITEMS",
    "EdgeRuntime",
    "EnterpriseBranch",
    "HostRuntime",
    "IspRuntime",
]

# Item count for the baseline archive/ directory listing on server hosts.
ARCHIVE_ITEMS = 2000


class EnterpriseBranch(NativeRouterEnv):
    ROUTING_PARAMETER_KINDS = frozenset({"import_preferences"})
    # Site LANs attach directly to site edge routers without an L2 learning switch.
    L2_CAPABILITIES = frozenset({"arp-broadcast"})
    LAB_NAME: ClassVar[str] = "enterprise_branch"
    LINK_TARGETS = LinkTargets(capacity_rate="10kbit", corruption_percentage="10")
    PROBE_PEERS = {
        "br1_corp_pc": "hq_corp_pc",
        "br2_corp_pc": "hq_corp_pc",
        "hq_corp_pc": "br1_corp_pc",
        "br1_guest_pc": "br1_edge",
        "br2_guest_pc": "br2_edge",
        "br1_iot_pc": "br1_edge",
        "br2_iot_pc": "br2_edge",
    }
    # Deploys the netlab configurations stored under rendered/.
    STORES_RENDERED_CONFIGS = True
    TOPO_LEVEL = "medium"
    VERIFY_MAX_WAIT_SEC = 240
    # Site edges terminate WireGuard, VRFs and NAT, which XRd does not
    # provide; RouterOS runs them natively, while providers stay FRR.
    NATIVE_PROFILE_ROLES = {
        "iosxr": frozenset({"provider"}),
        "routeros": frozenset({"edge"}),
    }
    NATIVE_PROFILE_SIZES = {"routeros": ("s",)}

    @classmethod
    def required_routing_scripts(
        cls, topo_size: str | None, device_profile: str | None
    ) -> dict[str, tuple[str, ...]]:
        if device_profile and "edge" in cls.NATIVE_PROFILE_ROLES.get(
            device_profile, ()
        ):
            return {}
        return {
            edge: ("tunnel.wireguard",)
            for edge in build_topo_spec(cast(TopoSize, topo_size or "s")).edge_names()
        }

    def __init__(
        self,
        topo_size: TopoSize = "s",
        routing_parameters: dict | None = None,
        device_profile: str | None = None,
        rendered: bool = True,
        routing_configs: dict[str, str] | None = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.topo_size: TopoSize = topo_size
        self.spec: TopoSpec = build_topo_spec(topo_size)
        self.lab = Lab(self.LAB_NAME)
        self.name = self.LAB_NAME
        self.built_tunnels: list[BuiltTunnel] = []
        self._edges: dict[str, EdgeRuntime] = {}
        self._isps: dict[str, IspRuntime] = {}
        self._hosts: dict[str, HostRuntime] = {}
        self._key_pairs = load_key_pairs()
        self._wan_pool = IPv4Network("100.64.0.0/16").subnets(new_prefix=30)
        self._tun_pool = IPv4Network("172.30.0.0/16").subnets(new_prefix=30)
        # Per-edge WG ListenPort allocator. Hubs that also terminate spoke-side
        # interconnect tunnels (HQ) must not reuse TunnelSpec.listen_port.
        self._edge_listen_ports: dict[str, int] = {}
        self.routing_design = RoutingDesign()

        self._create_nodes()
        self._wire_lans()
        self._wire_wan()
        self._build_tunnels()
        self._add_public_service()
        self._write_edge_configs()
        self._write_isp_configs()
        self._write_host_configs()

        from nika.net_env.synthesis.parameters import (
            RoutingParameters,
            apply_routing_parameters,
        )

        solved = (
            RoutingParameters.model_validate(routing_parameters)
            if routing_parameters is not None
            else None
        )
        apply_routing_parameters(self, solved)
        self._import_preferences = solved.import_preferences if solved else ()

        self.load_machines()
        self.desc = (
            "Enterprise hub-and-spoke Branch VPN over provider IP underlay. "
            "Site Edge routers terminate WireGuard tunnels and run eBGP for "
            "authorized business prefixes in per-role VRFs. Providers only "
            "forward tunnel endpoint reachability. "
            "HQ is the primary hub and DC2 a secondary data-center hub; HQ and "
            "DC2 interconnect over one tunnel per provider. Each branch has a "
            "primary tunnel to HQ over isp1, a backup tunnel to HQ over isp2, "
            "and a backup tunnel to DC2 over isp1; BGP local preference favors "
            "the primary, so branch traffic to DC2 and to other branches "
            "transits HQ while the backups stay established but idle. "
            "Guest and IoT VRFs (where present) are site-local by policy and are "
            "not advertised over the overlay; corporate and server VRFs span all "
            "sites. GUEST and IOT LANs break out "
            "locally: the Site Edge source-NATs them to the site's public "
            "address toward the public web service 198.51.100.10 behind isp1. "
            "Underlay delay gives a branch-to-hub RTT of about 80 ms and a "
            "branch-to-branch RTT (via the hub) of about 160 ms. "
            "Users generate traffic at all times: CORP PCs of the br1 regional "
            "office sync files continuously from the HQ file server (port "
            "8080, rate-limited per connection), HQ CORP holds DSCP EF calls "
            "with every site including a video link to br1, and guest users "
            "browse and upload through the NAT."
        )
        self.apply_device_profile(device_profile)
        from nika.net_env.synthesis.rendered import (
            deploy_netlab_scripts,
            use_rendered_configs,
        )

        if not getattr(routing_configs, "scripts", None):
            if routing_parameters is not None:
                # NIKA renders the solved routing; netlab configures the tunnels.
                deploy_netlab_scripts(self, routing_parameters)
            elif rendered:
                use_rendered_configs(self)
        if routing_configs is not None:
            apply_routing_configs(self, routing_configs)

    def probe_intent(self) -> ProbeIntent | None:
        """Overlay roles form one reachability domain; each local-only LAN its own."""
        overlay = [h.name for h in self._hosts.values() if h.role in OVERLAY_ROLES]
        local_only: dict[tuple[str, str], list[str]] = {}
        for host in self._hosts.values():
            if host.role in LOCAL_ONLY_ROLES:
                local_only.setdefault((host.site, host.role), []).append(host.name)
        return ProbeIntent.from_partitions(
            [overlay, *local_only.values()],
            max_expected_rtt_ms=MAX_OVERLAY_RTT_MS,
        )

    def router_roles(self) -> dict[str, list[str]]:
        providers = {isp_name_for(provider) for provider in self.spec.providers}
        roles = {"provider": [], "edge": []}
        for name, identity in self.machine_identities.items():
            if identity.role is NodeRole.ROUTER:
                roles["provider" if name in providers else "edge"].append(name)
        return roles

    def native_router_config(self, profile: str, name: str):
        """Render RouterOS Site Edges from their design, not the FRR sketch."""
        if profile != "routeros":
            return None
        from nika.net_env.enterprise_branch.routeros import edge_router

        return edge_router(self, name)

    def _provider_routes(self) -> str:
        from nika.net_env.enterprise_branch.verify import FRR_PROVIDER_ROUTES

        if self.device_profile == "iosxr":
            from nika.net_env.utils.iosxr.platform import IOSXR_ROUTES

            return IOSXR_ROUTES
        return FRR_PROVIDER_ROUTES

    def bgp_import_peers(self):
        from nika.net_env.synthesis.requirements import BgpImportPeer

        return tuple(
            BgpImportPeer(
                node=edge.name,
                interface=interface,
                local_asn=self.spec.sites[site].asn,
                remote_asn=self.spec.sites[tunnel[3]].asn,
                remote_address=tunnel[1],
            )
            for site, edge in self._edges.items()
            for interface, tunnel in edge.tunnels.items()
        )

    def overlay_interfaces(self) -> list[tuple[str, str]]:
        pairs: list[tuple[str, str]] = []
        for bt in self.built_tunnels:
            pairs.append((edge_name_for(bt.spoke), bt.spoke_iface))
            pairs.append((edge_name_for(bt.hub), bt.hub_iface))
        return pairs

    def post_restore(self) -> bool:
        from nika.net_env.enterprise_branch.wireguard import resume_peer_handshakes
        from nika.utils.logger import log_event
        from nika.utils.parallel import bounded_parallel_map

        nodes = []
        for node, identity in self.machine_identities.items():
            if "wireguard" not in identity.capabilities:
                continue
            if node in self.native_routers:
                log_event(
                    "env_restore_unsupported",
                    f"WireGuard session recovery is unavailable for {node}",
                    node=node,
                    device_profile=self.native_routers[node],
                )
                continue
            nodes.append(node)
        if not nodes:
            return False
        runtime = self.get_runtime()
        bounded_parallel_map(
            lambda edge: resume_peer_handshakes(
                runtime,
                edge.name,
                [(interface, tunnel[1]) for interface, tunnel in edge.tunnels.items()],
            ),
            [edge for edge in self._edges.values() if edge.name in nodes],
        )
        return True

    def _next_wan(self) -> IPv4Network:
        return next(self._wan_pool)

    def _next_tun(self) -> IPv4Network:
        return next(self._tun_pool)

    def _next_listen_port(self, site: str) -> int:
        """Allocate a unique WireGuard ListenPort on ``site``'s Site Edge."""
        port = self._edge_listen_ports.get(site, 51820)
        self._edge_listen_ports[site] = port + 1
        return port

    def _create_nodes(self) -> None:
        key_i = 0
        for site_name in self.spec.sites:
            ename = edge_name_for(site_name)
            machine = self.require_lab().new_machine(
                ename, **{"image": nika_image("frr"), "cpus": 0.5, "mem": "256m"}
            )
            self.declare_machine(
                ename,
                role=NodeRole.ROUTER,
                capabilities=("linux", "frr", "bgp", "wireguard"),
            )
            self._edges[site_name] = EdgeRuntime(
                name=ename, site=site_name, machine=machine, key_idx=key_i
            )
            self.routing_design.router(ename)
            key_i += 1

        for provider in self.spec.providers:
            iname = isp_name_for(provider)
            machine = self.require_lab().new_machine(
                iname, **{"image": nika_image("frr"), "cpus": 0.5, "mem": "256m"}
            )
            self.declare_machine(
                iname,
                role=NodeRole.ROUTER,
                capabilities=("linux", "frr"),
            )
            self._isps[provider] = IspRuntime(
                name=iname, provider=provider, machine=machine
            )
            self.routing_design.router(iname)

        for site in self.spec.sites.values():
            for lan in site.lans:
                for host_name in lan.host_names:
                    machine = self.require_lab().new_machine(
                        host_name,
                        **{
                            "image": nika_image("base"),
                            "cpus": 0.5,
                            "mem": "256m",
                        },
                    )
                    # Privileged: allow runtime net.ipv4.tcp_* sysctl writes used by
                    # tcp_receive_window_limited (Docker mounts those read-only
                    # otherwise).
                    machine.add_meta("privileged", True)
                    self.declare_machine(
                        host_name,
                        role=NodeRole.HOST,
                        capabilities=("linux",),
                        reachability_target=True,
                    )
                    self._hosts[host_name] = HostRuntime(
                        name=host_name,
                        machine=machine,
                        role=lan.role,
                        site=site.name,
                    )

    def _connect(self, a: str, b: str, link: str) -> None:
        lab = self.require_lab()
        lab.connect_machine_to_link(a, link)
        lab.connect_machine_to_link(b, link)

    def _wire_lans(self) -> None:
        for site in self.spec.sites.values():
            edge = self._edges[site.name]
            # Create Linux VRFs before enslaving LAN interfaces.
            # Host kernel must provide the vrf module (CI loads it explicitly).
            edge.cmd_list.append("modprobe vrf 2>/dev/null || true")
            for lan in site.lans:
                table = VRF_TABLE[lan.role]
                edge.cmd_list.append(f"ip link add {lan.vrf} type vrf table {table}")
                edge.cmd_list.append(f"ip link set dev {lan.vrf} up")
                # A lookup that misses the VRF table must not fall through to
                # the main table (kernel VRF setup guidance).
                edge.cmd_list.append(
                    f"ip route add table {table} unreachable default metric 4278198272"
                )
            for lan in site.lans:
                link = f"{edge.name}_{site.name}_{lan.role}"
                self.require_lab().connect_machine_to_link(edge.name, link)
                eth = f"eth{edge.eth_index}"
                e_ip = lan_edge_ip(site.site_id, lan.role)
                edge.cmd_list.append(f"ip link set dev {eth} master {lan.vrf}")
                edge.cmd_list.append(
                    self.routing_design.router(edge.name).add_interface(
                        eth, str(e_ip), link, vrf=lan.vrf
                    )
                )
                edge.cmd_list.append(f"ip link set dev {eth} up")
                edge.eth_index += 1
                for host_index, host_name in enumerate(lan.host_names):
                    host = self._hosts[host_name]
                    self.require_lab().connect_machine_to_link(host_name, link)
                    h_ip = lan_host_ip(site.site_id, lan.role, host_index)
                    host.cmd_list.append(f"ip addr add {h_ip} dev eth0")
                    host.cmd_list.append(f"ip route add default via {e_ip.ip} dev eth0")
                    host.ip = str(h_ip.ip)
                    if lan.role == "server":
                        host.cmd_list.extend(
                            [
                                "mkdir -p /var/www/archive",
                                f"dd if=/dev/zero of=/var/www/small.bin "
                                f"bs=1024 count={HTTP_SMALL_OBJECT_KB} "
                                f"status=none 2>/dev/null || true",
                                f"dd if=/dev/zero of=/var/www/large.bin "
                                f"bs=1M count={HTTP_LARGE_OBJECT_MB} "
                                f"status=none 2>/dev/null || true",
                                f"dd if=/dev/zero of=/var/www/{SYNC_OBJECT} "
                                f"bs=1M count={SYNC_OBJECT_MB} "
                                f"status=none 2>/dev/null || true",
                                # A published archive index: many small files
                                # behind one directory listing, like a
                                # release/download mirror.
                                f"for i in $(seq 1 {ARCHIVE_ITEMS}); do "
                                ": > /var/www/archive/item-$i; done",
                                *download_object_commands("/var/www"),
                                *static_http_commands(host.machine, docroot="/var/www"),
                            ]
                        )

    def _wire_wan(self) -> None:
        for site in self.spec.sites.values():
            edge = self._edges[site.name]
            for provider in site.wan_providers:
                isp = self._isps[provider]
                link = f"{edge.name}_{isp.name}"
                self._connect(edge.name, isp.name, link)
                subnet = self._next_wan()
                # edge gets .1, isp gets .2 of the /30 usable (network+1, network+2)
                edge_cidr = str(
                    IPv4Interface(f"{subnet.network_address + 1}/{subnet.prefixlen}")
                )
                isp_cidr = str(
                    IPv4Interface(f"{subnet.network_address + 2}/{subnet.prefixlen}")
                )
                edge_ip = str(subnet.network_address + 1)
                isp_ip = str(subnet.network_address + 2)
                wan_dev = f"eth{edge.eth_index}"
                isp_dev = f"eth{isp.eth_index}"
                edge.cmd_list.append(
                    self.routing_design.router(edge.name).add_interface(
                        wan_dev, edge_cidr, link
                    )
                )
                edge.eth_index += 1
                isp.cmd_list.append(
                    self.routing_design.router(isp.name).add_interface(
                        isp_dev, isp_cidr, link
                    )
                )
                isp.eth_index += 1
                edge.wan[provider] = (edge_cidr, isp_ip, edge_ip, wan_dev)
                # Healthy regional WAN propagation (Cisco SD-WAN small-branch
                # case study). Applied on both ends of each PE attachment so
                # branch→HQ one-way ≈ 40 ms and RTT ≈ 80 ms.
                delay = UNDERLAY_ONE_WAY_DELAY_MS
                edge.cmd_list.append(
                    f"tc qdisc replace dev {wan_dev} root netem delay {delay}ms || true"
                )
                isp.cmd_list.append(
                    f"tc qdisc replace dev {isp_dev} root netem delay {delay}ms || true"
                )
                # GUEST/IOT NAT uses routed /32 aliases on the primary WAN.
                # They model a managed NAT pool while keeping address
                # withdrawal independent from the provider-facing /30 that
                # carries the underlay. br1 holds a second pool address.
                if provider == site.wan_providers[0]:
                    suffixes = (10, 11) if site.name == "br1" else (10,)
                    for suffix in suffixes:
                        public_ip = nat_public_ip(site.site_id, suffix)
                        edge.cmd_list.append(
                            f"ip addr add {public_ip}/32 dev {wan_dev}"
                        )
                        isp.cmd_list.append(
                            self.routing_design.router(isp.name).add_static_route(
                                f"{public_ip}/32", edge_ip
                            )
                        )

    def _add_public_service(self) -> None:
        """The public web server on a LAN of the primary provider."""
        isp = self._isps[self.spec.providers[0]]
        machine = self.require_lab().new_machine(
            PUBLIC_SERVICE_HOST,
            **{"image": nika_image("base"), "cpus": 0.5, "mem": "256m"},
        )
        # Outside the enterprise: no node fault targets it and PingMesh does not
        # probe it; its provider link can still fail.
        self.declare_machine(
            PUBLIC_SERVICE_HOST,
            role=NodeRole.SERVER,
            capabilities=("linux", "http"),
        )
        self._connect(isp.name, PUBLIC_SERVICE_HOST, f"{isp.name}_public")
        isp.cmd_list.append(
            self.routing_design.router(isp.name).add_interface(
                f"eth{isp.eth_index}",
                f"{PUBLIC_SERVICE_GATEWAY}/{PUBLIC_SERVICE_PREFIXLEN}",
                f"{isp.name}_public",
            )
        )
        isp.eth_index += 1
        self.require_lab().create_file_from_list(
            [
                f"ip addr add {PUBLIC_SERVICE_IP}/{PUBLIC_SERVICE_PREFIXLEN} dev eth0",
                f"ip route add default via {PUBLIC_SERVICE_GATEWAY}",
            ],
            f"{machine.name}.startup",
        )

    def _build_tunnels(self) -> None:
        for tspec in self.spec.tunnels:
            self._add_tunnel(tspec)

    def _add_tunnel(self, tspec: TunnelSpec) -> None:
        spoke_site = tspec.local_site
        hub_site = tspec.remote_site
        spoke = self._edges[spoke_site]
        hub = self._edges[hub_site]
        provider = tspec.provider
        if provider not in spoke.wan or provider not in hub.wan:
            raise RuntimeError(
                f"Tunnel {spoke_site}->{hub_site} via {provider} missing WAN attachment"
            )
        spoke_wan = spoke.wan[provider][2]
        hub_wan = hub.wan[provider][2]
        subnet = self._next_tun()
        # hub .1, spoke .2
        hub_tun = IPv4Interface(f"{subnet.network_address + 1}/30")
        spoke_tun = IPv4Interface(f"{subnet.network_address + 2}/30")
        spoke_iface = tspec.iface
        hub_iface = hub_iface_for(spoke_site, hub_site, backup=not tspec.primary)

        # Unique ListenPort per iface on each edge (HQ is both spoke and hub).
        hub_port = self._next_listen_port(hub_site)
        spoke_port = self._next_listen_port(spoke_site)

        spoke.tunnels[spoke_iface] = (
            str(spoke_tun),
            str(hub_tun.ip),
            spoke_port,
            hub_site,
            tspec.primary,
            tspec.local_pref,
            hub_wan,
        )
        hub.tunnels[hub_iface] = (
            str(hub_tun),
            str(spoke_tun.ip),
            hub_port,
            spoke_site,
            tspec.primary,
            tspec.local_pref,
            spoke_wan,
        )

        # Underlay host routes to remote WAN endpoints via matching ISP PE
        spoke_isp_gw = spoke.wan[provider][1]
        hub_isp_gw = hub.wan[provider][1]
        spoke.cmd_list.append(
            self.routing_design.router(spoke.name).add_static_route(
                f"{hub_wan}/32", spoke_isp_gw
            )
        )
        hub.cmd_list.append(
            self.routing_design.router(hub.name).add_static_route(
                f"{spoke_wan}/32", hub_isp_gw
            )
        )

        self.built_tunnels.append(
            BuiltTunnel(
                spoke=spoke_site,
                hub=hub_site,
                provider=provider,
                primary=tspec.primary,
                local_pref=tspec.local_pref,
                spoke_iface=spoke_iface,
                hub_iface=hub_iface,
                spoke_tunnel_ip=str(spoke_tun.ip),
                hub_tunnel_ip=str(hub_tun.ip),
                spoke_wan_ip=spoke_wan,
                hub_wan_ip=hub_wan,
                listen_port_spoke=spoke_port,
                listen_port_hub=hub_port,
            )
        )

    def _write_edge_configs(self) -> None:
        write_edge_configs(
            lab=self.require_lab(),
            spec=self.spec,
            edges=self._edges,
            built_tunnels=self.built_tunnels,
            key_pairs=self._key_pairs,
            routing_design=self.routing_design,
        )

    def _write_isp_configs(self) -> None:
        write_isp_configs(lab=self.require_lab(), isps=self._isps)

    def _write_host_configs(self) -> None:
        for host in self._hosts.values():
            self.require_lab().create_file_from_list(
                host.cmd_list, f"{host.name}.startup"
            )

    def link_probe_target(self, ctx):
        branches = [
            h for h in ctx.host_pool if "_corp_pc" in h and not h.startswith("hq_")
        ]
        source = ctx.rng.choice(branches) if branches else ctx.host0
        return {
            "host_name": source,
            "intf_name": "eth0",
            "probe_dst_ip": "10.0.20.2",
            "observer_device": source,
        }

    def forwarding_probe_target(self, ctx, destination):
        # File downloads cross the corporate LAN port on their destination edge.
        sites = [site for site in self.spec.sites.values() if not site.is_hub]
        if not sites:
            return None
        site = ctx.rng.choice(sites)
        for port, lan in enumerate(site.lans):
            if lan.role == "corp":
                if not lan.host_names:
                    return None
                return {
                    "forwarding_device": f"{site.name}_edge",
                    "intf_name": f"eth{port}",
                    "observer_device": ctx.rng.choice(lan.host_names),
                }
        return None

    def path_mtu_egress(self, rng, routers, interfaces):
        # Each site's primary WAN peer has an address for the DF probe.
        site = rng.choice(
            [
                site
                for site in self.spec.sites.values()
                if f"{site.name}_edge" in routers
            ]
        )
        return f"{site.name}_edge", f"eth{len(site.lans)}"

    def target_roles(self) -> dict[str, list[str]]:
        """CORP/SERVER hosts on the overlay business path; edges as routers."""
        hosts = list(self.hosts or [])
        routers = list(self.routers or [])
        corp = [
            h
            for h in hosts
            if "_corp_pc" in h or h.endswith("_srv") or h.endswith("_srv2")
        ] or [h for h in hosts if "_guest_pc" not in h and "_iot_pc" not in h]
        edges = [r for r in routers if r.endswith("_edge")] or routers
        return {
            **super().target_roles(),
            "hosts": corp,
            "host1_pool": corp,
            "routers": edges,
            "edges": edges,
            "web": [h for h in corp if h.startswith("hq_")] or corp,
            "attacker_pool": [h for h in corp if h.startswith("br1_")] or corp,
            "access_routers": edges,
            "bgp_originators": edges,
            "l2_endpoints": sorted(corp, key=lambda h: h != "br1_corp_pc"),
        }

    @classmethod
    def path_rate_limit_kbps(cls, device_profile: str | None) -> int | None:
        """Under a send cap, business transfers share the shrunk BE class."""
        cap = super().path_rate_limit_kbps(device_profile)
        if cap is None:
            return None
        return min(overlay_be_kbit(overlay_qos_for(size, cap)) for size in SCALE)

    def background_rate_limit_kbps(self) -> int | None:
        """Background transfers share the selected topology's best-effort class."""
        return overlay_be_kbit(
            overlay_qos_for(self.spec.size, self.router_rate_limit_kbps())
        )

    def link_symptom_targets(self, node: str, intf: str) -> dict[str, str] | None:
        """A guest host reaches the public web server through its Site Edge NAT."""
        machine = self.require_lab().machines.get(node)
        match = re.fullmatch(r"eth(\d+)", intf)
        link = (
            machine.interfaces.get(int(match.group(1))) if machine and match else None
        )
        ends = set(link.link.machines) if link is not None else set()
        if PUBLIC_SERVICE_HOST not in ends | {node}:
            return None
        guest = next(
            lan.host_names[0]
            for site in self.spec.sites.values()
            for lan in site.lans
            if lan.role == "guest"
        )
        return {"observer_device": guest, "probe_dst_ip": PUBLIC_SERVICE_IP}

    def nat_probe_server(self) -> tuple[str, str]:
        return PUBLIC_SERVICE_HOST, PUBLIC_SERVICE_IP

    def business_workload(self):
        from nika.net_env.enterprise_branch.workload import build_workload

        workload = build_workload(
            self.spec, self.frr_routers(), self.router_rate_limit_kbps()
        )
        # Native routers (XRd providers, RouterOS edges) cannot run the
        # programs; a process placed there would leave its clients idle.
        stranded = sorted(
            {p.node for p in workload.processes} & set(self.native_routers)
        )
        if stranded:
            raise ValueError(f"Business workload placed on native routers: {stranded}")
        return workload

    def _target_size(self) -> TopoSize:
        return self.topo_size if self.topo_size in SCALE else "s"

    def wireguard_hq_peer_targets(self) -> list[tuple[str, str]]:
        """(Branch edge, WireGuard iface) pairs with a primary HQ peer."""
        return primary_hq_peer_targets(self._target_size())

    def wireguard_failover_targets(self) -> list[tuple[str, str, str, str]]:
        """Standby peers on an independent provider, paired with the primary WAN."""
        from nika.topology.inventory import (
            iter_link_termination_points,
            parse_endpoint,
        )

        targets = []
        for spoke in self.spec.branch_names():
            edge = self._edges[spoke]
            primary = next(
                t for t in self.built_tunnels if t.spoke == spoke and t.primary
            )
            wan = edge.wan[primary.provider][3]
            peer = next(
                parse_endpoint(str(endpoint))
                for _, endpoints in iter_link_termination_points(self)
                if f"{edge.name}:{wan}" in {str(e) for e in endpoints}
                for endpoint in endpoints
                if str(endpoint) != f"{edge.name}:{wan}"
            )
            for tunnel in self.built_tunnels:
                if (
                    tunnel.spoke == spoke
                    and not tunnel.primary
                    and tunnel.provider != primary.provider
                ):
                    targets.append((edge.name, tunnel.spoke_iface, *peer))
        return targets

    def remote_prefixes_for_spoke(self, spoke: str) -> list[str]:
        """Advertised CORP/SERVER prefixes not owned by ``spoke``."""
        return remote_advertised_prefixes_for_spoke(self._target_size(), spoke)

    def bgp_hijack_targets(self) -> list[HijackTarget]:
        """Originations that divert another site's traffic to the hijacker."""
        return bgp_hijack_targets(self._target_size())

    def dscp_remark_targets(self) -> list[DscpRemarkTarget]:
        """Eligible LAN→overlay DSCP remark targets with EF path endpoints."""
        return dscp_remark_inject_targets(self._target_size())

    def primary_wan_interface(self) -> str:
        """Primary ISP WAN on ``br1_edge`` (hosts GUEST NAT /32 aliases)."""
        # LANs occupy eth0..ethN-1; first WAN is ethN.
        return f"eth{len(SCALE[self._target_size()].branch_roles)}"

    @classmethod
    def default_probe_path(cls, *, topo_size: str = "s", **deploy_kwargs) -> ProbePath:
        return ProbePath(
            src_host="br1_corp_pc",
            dst_ip="10.0.20.2",
            dst_host="hq_srv",
            http_url="http://10.0.20.2/small.bin",
            control_plane_host="br1_edge",
            peer_host="hq_corp_pc",
        )

    def branch_overlay_capability(self):
        from nika.net_env.enterprise_branch.capabilities import (
            EnterpriseBranchOverlayAdapter,
        )

        return EnterpriseBranchOverlayAdapter(self)

    def web_tier_capability(self):
        from nika.net_env.enterprise_branch.capabilities import (
            EnterpriseBranchWebTierAdapter,
        )

        return EnterpriseBranchWebTierAdapter(self)

    def startup_verify_lab(self) -> dict:
        from nika.net_env.enterprise_branch.verify import (
            verify_enterprise_branch_lab_startup,
        )

        return self._verify(
            verify_enterprise_branch_lab_startup,
            import_preferences=self._import_preferences,
        )

    def verify_lab(self) -> dict:
        from nika.net_env.enterprise_branch.verify import (
            verify_enterprise_branch_lab,
        )

        return self._verify(
            verify_enterprise_branch_lab, provider_routes=self._provider_routes()
        )

    def _verify(self, verify, **extra) -> dict:
        runtime = self.get_runtime()
        kwargs = dict(
            scenario_name=self.LAB_NAME,
            topo_size=self.topo_size,
            built_tunnels=self.built_tunnels,
            spec=self.spec,
            **extra,
        )
        if self.device_profile != "routeros":
            return verify(runtime, **kwargs)
        from nika.net_env.enterprise_branch.routeros import RouterOsEdgeView
        from nika.net_env.utils.routeros.common import with_routeros_config_check

        result = verify(runtime, edge_view=RouterOsEdgeView(), **kwargs)
        return with_routeros_config_check(runtime, sorted(self.native_routers), result)
