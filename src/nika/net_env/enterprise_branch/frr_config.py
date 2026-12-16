"""FRR config rendering, routing-design recording, and node config writers for Enterprise Branch."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, TypedDict

from Kathara.model.Machine import Machine

from nika.config import pkg_path
from nika.net_env.enterprise_branch.addressing import nat_public_ip, vrf_name
from nika.net_env.enterprise_branch.topology import (
    LOCAL_ONLY_ROLES,
    OVERLAY_ROLES,
    BuiltTunnel,
    TopoSpec,
    overlay_qos_for,
    overlay_qos_startup_cmds,
)
from nika.net_env.synthesis.configuration import netlab_script_command
from nika.net_env.synthesis.design import (
    DesignRouter,
    PolicyEntry,
    PrefixEntry,
    RetainedStatements,
    RoutingDesign,
    WireGuardTunnel,
)

PROVIDER_DAEMONS = """\
zebra=yes
bgpd=no
ospfd=no
ospf6d=no
ripd=no
ripngd=no
isisd=no
pimd=no
ldpd=no
nhrpd=no
eigrpd=no
babeld=no
sharpd=no
staticd=no
pbrd=no
bfdd=no
fabricd=no
vtysh_enable=yes
zebra_options=" -s 90000000 --daemon -A 127.0.0.1"
"""


@dataclass
class EdgeRuntime:
    name: str
    site: str
    machine: Machine
    eth_index: int = 0
    cmd_list: list[str] = field(default_factory=list)
    # provider -> (local_wan_cidr, isp_pe_ip, local_wan_ip, interface)
    wan: dict[str, tuple[str, str, str, str]] = field(default_factory=dict)
    # iface -> (local_tunnel_cidr, peer_tunnel_ip, listen_port, remote_site, primary, local_pref, remote_wan_ip)
    tunnels: dict[str, tuple[str, str, int, str, bool, int, str]] = field(
        default_factory=dict
    )
    key_idx: int = 0


@dataclass
class IspRuntime:
    name: str
    provider: str
    machine: Machine
    eth_index: int = 0
    cmd_list: list[str] = field(default_factory=list)


@dataclass
class HostRuntime:
    name: str
    machine: Machine
    cmd_list: list[str] = field(default_factory=list)
    ip: str = ""
    role: str = ""
    site: str = ""


class _EdgeDesign(TypedDict):
    asn: int
    router_id: str
    is_hub: bool
    overlay_roles: tuple[str, ...]
    local_adv_prefixes: list[str]
    tunnels: dict[str, tuple[str, str, int, str, bool, int, str]]
    peer_asns: dict[str, int]


def _edge_policies(
    *, is_hub: bool, local_adv_prefixes: list[str], tunnels: dict
) -> tuple[dict[str, list[PrefixEntry]], dict[str, list[PolicyEntry]], str]:
    """Return the edge's prefix lists, route maps and overlay export map."""
    prefix_lists = {
        "ENTERPRISE": [PrefixEntry("10.0.0.0/8", le=24)],
        "LOCAL-ADV": [PrefixEntry(prefix) for prefix in local_adv_prefixes]
        or [PrefixEntry("0.0.0.0/0", permit=False, le=32)],
    }
    policies = {
        "RM-OUT-LOCAL": [PolicyEntry(match_prefix_list="LOCAL-ADV")],
        "RM-OUT-TRANSIT": [PolicyEntry(match_prefix_list="ENTERPRISE")],
    }
    for iface, tunnel in tunnels.items():
        policies[f"RM-IN-{iface}"] = [
            PolicyEntry(match_prefix_list="ENTERPRISE", local_preference=tunnel[5])
        ]
    return prefix_lists, policies, "RM-OUT-TRANSIT" if is_hub else "RM-OUT-LOCAL"


def _vrf_bgp_instance(
    asn: int, router_id: str, role: str, overlay_roles: tuple[str, ...]
) -> list[str]:
    return [
        f"router bgp {asn} vrf {vrf_name(role)}",
        f" bgp router-id {router_id}",
        " no bgp ebgp-requires-policy",
        " !",
        " address-family ipv4 unicast",
        "  redistribute connected",
        # FRR 10.x accepts `import vrf default` only (no inline route-map).
        # Guest/IOT have no BGP VRF instance, so they never import overlay.
        "  import vrf default",
        *(
            f"  import vrf {vrf_name(other)}"
            for other in overlay_roles
            if other != role
        ),
        " exit-address-family",
        "!",
        "!",
    ]


def _vrf_leaking(asn: int, router_id: str, overlay_roles: tuple[str, ...]) -> str:
    """Return the default-table/business-VRF imports for a generated config."""
    return (
        "\n".join(f"vrf {vrf_name(role)}\nexit-vrf\n" for role in overlay_roles)
        + f"\nrouter bgp {asn}\n address-family ipv4 unicast\n"
        + "".join(f"  import vrf {vrf_name(role)}\n" for role in overlay_roles)
        + " exit-address-family\n!\n"
        + "\n".join(
            "\n".join(_vrf_bgp_instance(asn, router_id, role, overlay_roles)) + "\n"
            for role in overlay_roles
        )
    )


def _render_edge_frr(
    *,
    hostname: str,
    asn: int,
    router_id: str,
    is_hub: bool,
    overlay_roles: tuple[str, ...],
    local_adv_prefixes: list[str],
    tunnels: dict[str, tuple[str, str, int, str, bool, int, str]],
    peer_asns: dict[str, int],
) -> str:
    """Build FRR conf: default-VRF eBGP overlay + per-business-VRF import/export."""
    prefix_lists, policies, out_map = _edge_policies(
        is_hub=is_hub, local_adv_prefixes=local_adv_prefixes, tunnels=tunnels
    )
    lines: list[str] = [
        "!",
        f"hostname {hostname}",
        "!",
        "log file /var/log/frr/frr.log",
        "!",
    ]
    for name, entries in prefix_lists.items():
        for seq, entry in enumerate(entries, 1):
            action = "permit" if entry.permit else "deny"
            le = f" le {entry.le}" if entry.le is not None else ""
            lines.append(
                f"ip prefix-list {name} seq {seq * 5} {action} {entry.prefix}{le}"
            )
        lines.append("!")
    for name, entries in policies.items():
        for seq, entry in enumerate(entries, 1):
            lines.append(
                f"route-map {name} {'permit' if entry.permit else 'deny'} {seq * 10}"
            )
            if entry.match_prefix_list:
                lines.append(f" match ip address prefix-list {entry.match_prefix_list}")
            if entry.local_preference is not None:
                lines.append(f" set local-preference {entry.local_preference}")
            lines.append("!")

    for role in overlay_roles:
        vname = vrf_name(role)
        lines.extend([f"vrf {vname}", "exit-vrf", "!"])

    lines.extend(
        [
            f"router bgp {asn}",
            f" bgp router-id {router_id}",
            " no bgp ebgp-requires-policy",
        ]
    )
    for iface, (
        local_cidr,
        peer_tun_ip,
        _port,
        remote_site,
        _primary,
        _local_pref,
        _rwan,
    ) in tunnels.items():
        remote_asn = peer_asns[remote_site]
        local_ip = local_cidr.split("/")[0]
        map_name = f"RM-IN-{iface}"
        lines.append(f" neighbor {peer_tun_ip} remote-as {remote_asn}")
        lines.append(f" neighbor {peer_tun_ip} update-source {local_ip}")
        lines.append(f" neighbor {peer_tun_ip} route-map {out_map} out")
        lines.append(f" neighbor {peer_tun_ip} route-map {map_name} in")
        if is_hub:
            lines.append(f" neighbor {peer_tun_ip} next-hop-self")
    lines.extend([" !", " address-family ipv4 unicast"])
    for role in overlay_roles:
        lines.append(f"  import vrf {vrf_name(role)}")
    for _iface, (
        _local_cidr,
        peer_tun_ip,
        _port,
        _remote_site,
        _primary,
        _local_pref,
        _rwan,
    ) in tunnels.items():
        lines.append(f"  neighbor {peer_tun_ip} activate")
    lines.extend([" exit-address-family", "!", "!"])

    for role in overlay_roles:
        lines.extend(_vrf_bgp_instance(asn, router_id, role, overlay_roles))

    lines.extend(["line vty", "!", ""])
    return "\n".join(lines)


def _record_edge_design(
    router: DesignRouter,
    *,
    asn: int,
    router_id: str,
    is_hub: bool,
    overlay_roles: tuple[str, ...],
    local_adv_prefixes: list[str],
    tunnels: dict[str, tuple[str, str, int, str, bool, int, str]],
    peer_asns: dict[str, int],
    wireguard: dict[str, WireGuardTunnel],
) -> None:
    """Record the overlay routing that ``_render_edge_frr`` renders."""
    prefix_lists, policies, out_map = _edge_policies(
        is_hub=is_hub, local_adv_prefixes=local_adv_prefixes, tunnels=tunnels
    )
    router.asn = asn
    router.router_id = router_id
    router.ebgp_requires_policy = False
    router.prefix_lists = prefix_lists
    router.policies = policies
    for iface, (local_cidr, peer_ip, _port, remote_site, *_rest) in tunnels.items():
        local_ip = local_cidr.split("/")[0]
        router.add_interface(
            iface,
            local_cidr,
            "tunnel_" + "_".join(sorted((local_ip, peer_ip))),
            wireguard=wireguard.get(iface),
        )
        router.add_neighbor(
            peer_ip,
            peer_asns[remote_site],
            interface=iface,
            import_policy=f"RM-IN-{iface}",
            export_policy=out_map,
        )
    router.retained.append(
        RetainedStatements(
            capability="default-to-business VRF imports",
            reason="netlab's vrf module leaks routes only between VRFs, not the global table",
            text=_vrf_leaking(asn, router_id, overlay_roles),
        )
    )


def write_edge_configs(
    *,
    lab: Any,
    spec: TopoSpec,
    edges: dict[str, EdgeRuntime],
    built_tunnels: list[BuiltTunnel],
    key_pairs: list[tuple[str, str]],
    routing_design: RoutingDesign,
) -> None:
    """Emit FRR configs, WireGuard/QoS/NAT startup commands, and design metadata for all site edges."""
    for site_name, edge in edges.items():
        site = spec.sites[site_name]
        edge.cmd_list.insert(0, "sysctl -w net.ipv4.ip_forward=1")
        edge.cmd_list.insert(1, "sysctl -w net.ipv4.conf.all.rp_filter=0")
        edge.cmd_list.insert(2, "sysctl -w net.ipv4.conf.default.rp_filter=0")
        priv, pub = key_pairs[edge.key_idx]

        # WireGuard tunnels: netlab generates the interfaces and peers from
        # these endpoints; the edge startup runs netlab's script.
        wireguard = {}
        for bt in built_tunnels:
            if site_name == bt.spoke:
                iface, listen_port = bt.spoke_iface, bt.listen_port_spoke
            elif site_name == bt.hub:
                iface, listen_port = bt.hub_iface, bt.listen_port_hub
            else:
                continue
            wireguard[iface] = WireGuardTunnel(
                source=edge.wan[bt.provider][3],
                private_key=priv,
                public_key=pub,
                listen_port=listen_port,
            )
        if wireguard:
            edge.cmd_list.append(netlab_script_command("tunnel.wireguard"))
            # netlab's WireGuard script sets per-interface sysctls, which
            # an unprivileged container cannot write.
            edge.machine.add_meta("privileged", True)
        for iface in wireguard:
            # The startup addresses each tunnel, as it does every Linux
            # interface; netlab's script creates the interface and peer.
            edge.cmd_list.append(
                f"ip addr replace {edge.tunnels[iface][0]} dev {iface}"
            )
            # Healthy overlay egress QoS: EF vs BE classes; no DSCP rewrite.
            qos = overlay_qos_for(spec.size)
            edge.cmd_list.extend(overlay_qos_startup_cmds(iface, qos))

        # Local-only VRFs: default via primary ISP PE in default VRF + NAT.
        local_only = [lan for lan in site.lans if lan.role in LOCAL_ONLY_ROLES]
        if local_only:
            primary_wan = edge.wan[site.wan_providers[0]]
            primary_pe = primary_wan[1]
            primary_wan_dev = primary_wan[3]
            edge.cmd_list.extend(
                [
                    "nft add table ip nat || true",
                    "nft 'add chain ip nat POSTROUTING { type nat hook postrouting priority 100 ; }' || true",
                    "nft add table ip filter || true",
                    "nft 'add chain ip filter FORWARD { type filter hook forward priority 0 ; policy accept; }' || true",
                ]
            )
            for lan in local_only:
                edge.cmd_list.extend(
                    (
                        f"ip route add vrf {lan.vrf} default via {primary_pe} "
                        f"dev {primary_wan_dev} || true",
                        # Conntrack applies reverse NAT before the main-table
                        # route lookup.  Point that lookup back into the
                        # local VRF so replies reach the guest interface.
                        f"ip route add {lan.prefix} dev {lan.vrf} || true",
                    )
                )
                edge.cmd_list.append(
                    f"nft add rule ip nat POSTROUTING ip saddr {lan.prefix} "
                    f"snat to {nat_public_ip(site.site_id)} || true"
                )
                edge.cmd_list.append(
                    f"nft add rule ip filter FORWARD ip saddr {lan.prefix} "
                    "ip daddr 10.0.0.0/8 drop || true"
                )

        overlay_roles = tuple(
            lan.role for lan in site.lans if lan.role in OVERLAY_ROLES
        )
        local_adv = [lan.prefix for lan in site.lans if lan.advertise]
        peer_asns = {name: s.asn for name, s in spec.sites.items()}
        rid = next(iter(edge.wan.values()))[2]
        design = _EdgeDesign(
            asn=site.asn,
            router_id=rid,
            is_hub=site.is_hub,
            overlay_roles=overlay_roles,
            local_adv_prefixes=local_adv,
            tunnels=edge.tunnels,
            peer_asns=peer_asns,
        )
        frr = _render_edge_frr(hostname=edge.name, **design)
        _record_edge_design(
            routing_design.router(edge.name), wireguard=wireguard, **design
        )
        edge.machine.create_file_from_path(
            str(pkg_path("net_env/utils/kathara/bgp/daemons")), "/etc/frr/daemons"
        )
        edge.machine.create_file_from_path(
            str(pkg_path("net_env/utils/kathara/bgp/vtysh.conf")),
            "/etc/frr/vtysh.conf",
        )
        edge.machine.create_file_from_string(frr, "/etc/frr/frr.conf")
        edge.cmd_list.append("service frr start")
        lab.create_file_from_list(edge.cmd_list, f"{edge.name}.startup")


def write_isp_configs(*, lab: Any, isps: dict[str, IspRuntime]) -> None:
    """Emit FRR daemon/config files and startup scripts for provider routers."""
    for isp in isps.values():
        isp.cmd_list.insert(0, "sysctl -w net.ipv4.ip_forward=1")
        isp.machine.create_file_from_string(PROVIDER_DAEMONS, "/etc/frr/daemons")
        isp.machine.create_file_from_path(
            str(pkg_path("net_env/utils/kathara/bgp/vtysh.conf")),
            "/etc/frr/vtysh.conf",
        )
        isp.machine.create_file_from_string(
            f"!\nhostname {isp.name}\n!\nlog file /var/log/frr/frr.log\n!\nline vty\n!\n",
            "/etc/frr/frr.conf",
        )
        isp.cmd_list.append("service frr start")
        lab.create_file_from_list(isp.cmd_list, f"{isp.name}.startup")
