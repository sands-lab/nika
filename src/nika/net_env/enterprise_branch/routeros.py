"""Render enterprise_branch Site Edges as RouterOS 7 auto-import scripts.

The RouterOS edge keeps the FRR edge's forwarding and isolation model:

* The WAN, the provider host routes and the guest NAT pool stay in ``main``,
  like the FRR default VRF's underlay.
* WireGuard tunnels and the overlay eBGP sessions run in the ``overlay`` VRF.
  RouterOS cannot export ``main`` through BGP VPN, so the overlay gets its own
  table.
* BGP VPN route targets leak the overlay's BGP routes into each business VRF
  and export each business VRF's connected LAN to the overlay. This matches
  FRR's ``import vrf default`` and ``import vrf vrf_<role>``: business VRFs
  also import each other's local LANs, and local-only VRFs import nothing.
* Local-only VRFs reach the Internet through a cross-VRF default route,
  source NAT and a forward drop towards 10.0.0.0/8.
* Overlay egress QoS uses packet marks and a queue tree that mirror the HTB
  EF and BE classes.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from ipaddress import IPv4Interface, IPv4Network

from nika.net_env.enterprise_branch.edge_view import FrrEdgeView
from nika.net_env.enterprise_branch.topology import (
    DSCP_EF,
    LOCAL_ONLY_ROLES,
    OVERLAY_ROLES,
    OverlayQosSpec,
    overlay_be_kbit,
    overlay_qos_within,
    routeros_rate,
)
from nika.net_env.isp.routeros import _filter_rule
from nika.net_env.utils.routeros.common import INTERFACE_RATE_KBPS, bridged_interface

OVERLAY_VRF = "overlay"
_ENTERPRISE = "dst in 10.0.0.0/8 && dst-len <= 24"
_VPN_TARGETS = {"overlay": 1, "corp": 10, "server": 20}


@dataclass(frozen=True)
class RouterOsLan:
    role: str
    vrf: str
    prefix: str
    gateway: str
    iface: str


@dataclass(frozen=True)
class RouterOsTunnel:
    iface: str
    address: str
    peer_address: str
    listen_port: int
    peer_public_key: str
    peer_endpoint: str
    peer_port: int
    remote_asn: int
    local_pref: int
    # Ordered (RouterOS match, accept, local preference) import terms; the
    # default is the design's single enterprise-aggregate term.
    imports: tuple[tuple[str, bool, int | None], ...] = ()


@dataclass(frozen=True)
class RouterOsEdge:
    name: str
    asn: int
    router_id: str
    is_hub: bool
    private_key: str
    lans: tuple[RouterOsLan, ...]
    # (container interface, CIDR, provider gateway) per WAN attachment.
    wans: tuple[tuple[str, str, str], ...]
    public_addresses: Mapping[str, tuple[str, ...]]
    underlay_routes: tuple[tuple[str, str], ...]
    tunnels: tuple[RouterOsTunnel, ...]
    advertised: tuple[str, ...]


def qos_marks(iface: str) -> tuple[str, str]:
    """Return the EF and BE packet marks of one overlay egress."""
    return f"{iface}-ef", f"{iface}-be"


def render_overlay_qos(iface: str, qos: OverlayQosSpec) -> list[str]:
    """Classify EF into a reserved class and cap BE, like the HTB on FRR edges."""
    be_kbit = overlay_be_kbit(qos)
    rate, be_rate = routeros_rate(qos.rate_kbit), routeros_rate(be_kbit)
    ef, be = qos_marks(iface)
    return [
        "/ip firewall mangle add chain=postrouting "
        f"out-interface={iface} dscp={DSCP_EF} action=mark-packet "
        f"new-packet-mark={ef} passthrough=no comment=overlay-qos",
        "/ip firewall mangle add chain=postrouting "
        f"out-interface={iface} action=mark-packet new-packet-mark={be} "
        "passthrough=no comment=overlay-qos",
        f"/queue tree add name={iface} parent={iface} max-limit={rate}",
        f"/queue tree add name={ef} parent={iface} packet-mark={ef} "
        f"limit-at={routeros_rate(qos.ef_kbit)} max-limit={rate} priority=1 "
        "queue=ef-fifo",
        f"/queue tree add name={be} parent={iface} packet-mark={be} "
        f"limit-at={be_rate} max-limit={be_rate} priority=2 "
        "queue=be-fq-codel",
    ]


def render_routeros_edge(edge: RouterOsEdge, qos: OverlayQosSpec) -> str:
    lines = [f"/system identity set name={edge.name}"]
    for lan in edge.lans:
        lines.append(
            f"/ip vrf add name={lan.vrf} interfaces={bridged_interface(lan.iface)}"
        )
    # RouterOS creates each VRF's routing table asynchronously; later
    # commands reference the tables by name.
    lines.append(":delay 2s")
    for lan in edge.lans:
        lines.append(
            f"/ip address add address={lan.gateway} "
            f"interface={bridged_interface(lan.iface)}"
        )
    for iface, cidr, _gateway in edge.wans:
        lines.append(
            f"/ip address add address={cidr} interface={bridged_interface(iface)}"
        )
        for address in edge.public_addresses.get(iface, ()):
            lines.append(
                f"/ip address add address={address}/32 "
                f"interface={bridged_interface(iface)}"
            )
    lines.extend(
        f"/ip route add dst-address={dst}/32 gateway={gateway}"
        for dst, gateway in edge.underlay_routes
    )
    lines.extend(_render_tunnels(edge))
    lines.extend(_render_local_only(edge))
    lines.extend(
        [
            "/queue type add name=ef-fifo kind=pfifo pfifo-limit=100",
            # Best effort is served by fq_codel, as on FRR edges: a flow above
            # its fair share of the class is dropped, not the others.
            "/queue type add name=be-fq-codel kind=fq-codel",
        ]
    )
    for tunnel in edge.tunnels:
        lines.extend(render_overlay_qos(tunnel.iface, qos))
    lines.extend(_render_bgp(edge))
    return "\n".join(lines) + "\n"


def _render_tunnels(edge: RouterOsEdge) -> list[str]:
    lines = []
    for tunnel in edge.tunnels:
        lines.extend(
            [
                f"/interface wireguard add name={tunnel.iface} "
                f'listen-port={tunnel.listen_port} mtu=1420 private-key="{edge.private_key}"',
                f"/interface wireguard peers add interface={tunnel.iface} "
                f'public-key="{tunnel.peer_public_key}" '
                f"endpoint-address={tunnel.peer_endpoint} "
                f"endpoint-port={tunnel.peer_port} allowed-address=0.0.0.0/0 "
                "persistent-keepalive=25s",
            ]
        )
    if edge.tunnels:
        lines.extend(
            [
                f"/ip vrf add name={OVERLAY_VRF} "
                f"interfaces={','.join(t.iface for t in edge.tunnels)}",
                ":delay 2s",
            ]
        )
    lines.extend(
        f"/ip address add address={t.address} interface={t.iface}" for t in edge.tunnels
    )
    return lines


def _render_local_only(edge: RouterOsEdge) -> list[str]:
    local = [lan for lan in edge.lans if lan.role in LOCAL_ONLY_ROLES]
    if not local or not edge.wans:
        return []
    primary_iface, _cidr, primary_gateway = edge.wans[0]
    # Each Site Edge translates to its own routed public address.
    public_ip = edge.public_addresses[primary_iface][0]
    lines = []
    for lan in local:
        iface = bridged_interface(lan.iface)
        lines.extend(
            [
                f"/ip route add dst-address=0.0.0.0/0 gateway={primary_gateway}@main "
                f"routing-table={lan.vrf}",
                # Replies are de-NATed in main; send them back into the VRF.
                f"/ip route add dst-address={lan.prefix} gateway={iface}@{lan.vrf}",
                f"/ip firewall nat add chain=srcnat src-address={lan.prefix} "
                f"action=src-nat to-addresses={public_ip} comment=guest-nat",
                f"/ip firewall filter add chain=forward src-address={lan.prefix} "
                "dst-address=10.0.0.0/8 action=drop comment=guest-nat",
            ]
        )
    return lines


def _render_bgp(edge: RouterOsEdge) -> list[str]:
    if not edge.tunnels:
        return []
    lines = []
    if edge.is_hub:
        lines.append(_filter_rule("POLICY-OUT", f"if ({_ENTERPRISE}) {{ accept; }}"))
    else:
        lines.extend(
            _filter_rule("POLICY-OUT", f"if (dst == {prefix}) {{ accept; }}")
            for prefix in edge.advertised
        )
    lines.append(_filter_rule("POLICY-OUT", "reject;"))
    for tunnel in edge.tunnels:
        chain = f"POLICY-IN-{tunnel.iface}"
        for match, accept, preference in tunnel.imports or (
            (_ENTERPRISE, True, tunnel.local_pref),
        ):
            action = "reject;"
            if accept:
                action = (
                    "accept;"
                    if preference is None
                    else f"set bgp-local-pref {preference}; accept;"
                )
            lines.append(_filter_rule(chain, f"if ({match}) {{ {action} }}"))
        lines.append(_filter_rule(chain, "reject;"))
    lines.append(
        f"/routing bgp instance add name=CORE as={edge.asn} "
        f"router-id={edge.router_id} vrf={OVERLAY_VRF}"
    )
    for tunnel in edge.tunnels:
        command = (
            f"/routing bgp connection add name={tunnel.iface} instance=CORE "
            f"local.role=ebgp local.address={IPv4Interface(tunnel.address).ip} "
            f"remote.address={tunnel.peer_address} remote.as={tunnel.remote_asn} "
            "afi=ip connect=yes listen=yes "
            f"input.filter=POLICY-IN-{tunnel.iface} output.filter-chain=POLICY-OUT "
            "output.redistribute=bgp-mpls-vpn"
        )
        if edge.is_hub:
            command += " nexthop-choice=force-self"
        lines.append(command)
    lines.extend(_render_vrf_leaking(edge))
    return lines


def _vpn(
    edge: RouterOsEdge,
    vrf: str,
    *,
    imports: Iterable[str],
    export: str,
    redistribute: str,
) -> str:
    targets = ",".join(f"{edge.asn}:{_VPN_TARGETS[item]}" for item in imports)
    return (
        f"/routing bgp vpn add name={vrf} vrf={vrf} instance=CORE "
        f"route-distinguisher={edge.asn}:{_VPN_TARGETS[export]} "
        f"import.route-targets={targets} "
        f"export.route-targets={edge.asn}:{_VPN_TARGETS[export]} "
        f"export.redistribute={redistribute} label-allocation-policy=per-vrf"
    )


def _render_vrf_leaking(edge: RouterOsEdge) -> list[str]:
    business = [lan for lan in edge.lans if lan.role in OVERLAY_ROLES]
    lines = [
        _vpn(
            edge,
            OVERLAY_VRF,
            imports=[lan.role for lan in business],
            export="overlay",
            redistribute="bgp",
        )
    ]
    lines.extend(
        _vpn(
            edge,
            lan.vrf,
            imports=["overlay", *(other.role for other in business if other != lan)],
            export=lan.role,
            redistribute="connected",
        )
        for lan in business
    )
    return lines


def _sketch_imports(frr_conf: str, iface: str):
    """Read a tunnel's FRR import route map as ordered RouterOS terms.

    Completed import preferences edit this route map in the FRR sketch. Each
    entry matches the enterprise aggregate list or one exact prefix and may set
    a local preference; FRR applies the first match and denies the rest, as the
    RouterOS chain does. Any other entry or list form is rejected.
    """
    lists: dict[str, list[str]] = {}
    entries: dict[int, list] = {}
    current = None
    for line in frr_conf.splitlines():
        if match := re.fullmatch(
            r"ip prefix-list (\S+) seq \d+ (permit|deny) (.+)", line
        ):
            lists.setdefault(match[1], []).append(
                match[3] if match[2] == "permit" else line
            )
            current = None
        elif match := re.fullmatch(
            rf"route-map RM-IN-{re.escape(iface)} (permit|deny) (\d+)", line
        ):
            if int(match[2]) in entries:
                raise ValueError(f"Repeated import route map entry on {iface}")
            current = entries[int(match[2])] = [match[1], None, None]
        elif current is not None and line.startswith(" "):
            if (
                match := re.fullmatch(r" match ip address prefix-list (\S+)", line)
            ) and current[1] is None:
                current[1] = match[1]
            elif (
                match := re.fullmatch(r" set local-preference (\d+)", line)
            ) and current[2] is None:
                current[2] = int(match[1])
            else:
                raise ValueError(f"Unsupported import route map statement on {iface}")
        else:
            current = None
    terms = []
    for _, (action, plist, preference) in sorted(entries.items()):
        prefixes = lists.get(plist)
        if prefixes == ["10.0.0.0/8 le 24"]:
            match = _ENTERPRISE
        elif prefixes and len(prefixes) == 1 and " " not in prefixes[0]:
            network = IPv4Network(prefixes[0])
            match = f"dst == {network} && dst-len == {network.prefixlen}"
        else:
            raise ValueError(f"Unsupported enterprise import policy on {iface}")
        terms.append((match, action == "permit", preference))
    if not terms:
        raise ValueError(f"Missing enterprise import policy on {iface}")
    return tuple(terms)


_VRF_PORT = re.compile(r"ip link set dev (eth\d+) master (\S+)")
_PUBLIC_ADDRESS = re.compile(r"ip addr add ([0-9.]+)/32 dev (eth\d+)")
_SHAPING = re.compile(r"tc qdisc (?:add|replace) dev eth\d+ root netem .*")


def edge_router(env, name: str):
    """Return the RouterOS rendering of Site Edge ``name`` of a built lab."""
    from nika.net_env.enterprise_branch.addressing import lan_edge_ip
    from nika.net_env.enterprise_branch.topology import overlay_qos_for
    from nika.net_env.utils.routeros.frr import RouterOsRouter

    edge = next((e for e in env._edges.values() if e.name == name), None)
    if edge is None:
        return None
    site = env.spec.sites[edge.site]
    # The FRR edge sketch names the port of each VRF and provider address.
    commands = [line.removesuffix(" || true") for line in edge.cmd_list]
    vrf_ports = {m[2]: m[1] for line in commands if (m := _VRF_PORT.fullmatch(line))}
    public: dict[str, list[str]] = {}
    for line in commands:
        if match := _PUBLIC_ADDRESS.fullmatch(line):
            public.setdefault(match[2], []).append(match[1])
    peer_asns = {site_name: spec.asn for site_name, spec in env.spec.sites.items()}
    frr_conf = env.lab.machines[name].fs.readtext("etc/frr/frr.conf")
    underlay, tunnels = [], []
    for bt in env.built_tunnels:
        if edge.site == bt.spoke:
            iface, remote = bt.spoke_iface, bt.hub
            endpoint, port = bt.hub_wan_ip, bt.listen_port_hub
        elif edge.site == bt.hub:
            iface, remote = bt.hub_iface, bt.spoke
            endpoint, port = bt.spoke_wan_ip, bt.listen_port_spoke
        else:
            continue
        underlay.append((endpoint, edge.wan[bt.provider][1]))
        local_cidr, peer_ip, listen_port, _, _, local_pref, _ = edge.tunnels[iface]
        tunnels.append(
            RouterOsTunnel(
                iface=iface,
                address=local_cidr,
                peer_address=peer_ip,
                listen_port=listen_port,
                peer_public_key=env._key_pairs[env._edges[remote].key_idx][1],
                peer_endpoint=endpoint,
                peer_port=port,
                remote_asn=peer_asns[remote],
                local_pref=local_pref,
                imports=_sketch_imports(frr_conf, iface),
            )
        )
    lans = tuple(
        RouterOsLan(
            role=lan.role,
            vrf=lan.vrf,
            prefix=lan.prefix,
            gateway=str(lan_edge_ip(site.site_id, lan.role)),
            iface=vrf_ports[lan.vrf],
        )
        for lan in site.lans
    )
    wans = tuple(
        (edge.wan[p][3], edge.wan[p][0], edge.wan[p][1]) for p in site.wan_providers
    )
    config = render_routeros_edge(
        RouterOsEdge(
            name=edge.name,
            asn=site.asn,
            router_id=next(iter(edge.wan.values()))[2],
            is_hub=site.is_hub,
            private_key=env._key_pairs[edge.key_idx][0],
            lans=lans,
            wans=wans,
            public_addresses={k: tuple(v) for k, v in public.items()},
            underlay_routes=tuple(dict.fromkeys(underlay)),
            tunnels=tuple(tunnels),
            advertised=tuple(lan.prefix for lan in site.lans if lan.advertise),
        ),
        overlay_qos_for(env.spec.size, INTERFACE_RATE_KBPS),
    )
    return RouterOsRouter(
        config,
        tuple(lan.iface for lan in lans) + tuple(wan[0] for wan in wans),
        tuple(line for line in commands if _SHAPING.fullmatch(line)),
    )


class RouterOsEdgeView(FrrEdgeView):
    """Native RouterOS observations for the same enterprise_branch checks."""

    def __init__(self) -> None:
        from nika.net_env.utils.routeros.common import CONFIG_LOG_COMMAND
        from nika.net_env.utils.routeros.platform import routeros_bgp_peer_query

        self.bgp_peers = routeros_bgp_peer_query()
        self.routing_process = CONFIG_LOG_COMMAND
        self.bgp_rib = _cli(
            f"/routing/route/print terse where routing-table={OVERLAY_VRF} "
            "and bgp and !filtered"
        )
        self.vrf_list = _cli("/ip/vrf/print terse")

    def routing_process_ok(self, edge: str, output: str) -> bool:
        from nika.net_env.utils.routeros.common import routeros_config_applied

        return routeros_config_applied([(edge, output)])

    def wireguard(self, iface: str) -> str:
        return _cli(f"/interface/wireguard/peers/print terse where interface={iface}")

    def wireguard_ok(self, iface: str, output: str) -> bool:
        from nika.net_env.utils.routeros.parse import routeros_terse_rows

        # A CLI error or an empty table is output too; require the peer row.
        try:
            rows = routeros_terse_rows(output)
        except ValueError:
            return False
        return any(row.get("interface") == iface for row in rows)

    def vrf_ribs(self, vrf: str, *, routing_table_first: bool) -> tuple[str, ...]:
        return (
            _cli(
                f"/routing/route/print terse where routing-table={vrf} and afi=ip "
                "and !filtered"
            ),
        )

    def route_lookup(self, vrf: str, address: str, prefix: str) -> str:
        return _cli(
            f"/routing/route/print terse where routing-table={vrf} and active "
            f"and dst-address={prefix}"
        )

    def overlay_path_ok(self, output: str) -> bool:
        return "%wg" in output or "172.30." in output

    def bgp_route(self, prefix: str) -> str:
        return _cli(
            f"/routing/route/print terse where routing-table={OVERLAY_VRF} and bgp "
            f"and active and dst-address={prefix}"
        )

    def installed_route(self, prefix: str) -> str:
        return self.bgp_route(prefix)

    def installed_next_hops(self, prefix: str, output: str) -> set[str]:
        from nika.net_env.utils.routeros.parse import routeros_terse_rows

        try:
            rows = routeros_terse_rows(output)
        except ValueError:
            return set()
        # ``immediate-gw`` reads ``address%interface``; ``gateway`` reads
        # ``address@vrf``.
        return {
            re.split("[%@]", row.get("immediate-gw") or row["gateway"])[0]
            for row in rows
            if row.get("dst-address") == prefix
            and (row.get("immediate-gw") or row.get("gateway"))
        }

    def qos(self, iface: str) -> tuple[str, ...]:
        return (
            _cli(f"/queue/tree/print terse where parent={iface}"),
            # RouterOS does not filter mangle rows by out-interface; the
            # checks select the interface's rows.
            _cli("/ip/firewall/mangle/print terse where chain=postrouting"),
        )

    def qos_checks(
        self, outputs: tuple[str, ...], qos: OverlayQosSpec
    ) -> dict[str, bool]:
        from nika.net_env.utils.routeros.parse import routeros_terse_rows

        try:
            trees, marks = (routeros_terse_rows(output) for output in outputs)
        except ValueError:
            return dict.fromkeys(("htb", "ef_class", "be_class", "rate"), False)
        by_mark = {row.get("packet-mark", ""): row for row in trees}
        root = next((row for row in trees if row.get("packet-mark", "") == ""), {})
        iface = root.get("name", "")
        ef_mark, be_mark = qos_marks(iface)
        # The edges were rendered within the CHR send cap.
        qos = overlay_qos_within(qos, INTERFACE_RATE_KBPS)
        be_kbit = overlay_be_kbit(qos)
        ef, be = by_mark.get(ef_mark, {}), by_mark.get(be_mark, {})
        classified = {
            row.get("new-packet-mark"): row
            for row in marks
            if row.get("out-interface") == iface and row.get("action") == "mark-packet"
        }
        return {
            "htb": bool(root),
            "ef_class": ef.get("priority") == "1"
            and ef.get("limit-at") == routeros_rate(qos.ef_kbit)
            and classified.get(ef_mark, {}).get("dscp") == str(DSCP_EF),
            "be_class": be.get("max-limit") == routeros_rate(be_kbit)
            and be_mark in classified,
            "rate": root.get("max-limit") == routeros_rate(qos.rate_kbit),
        }

    def ping(self, target: str) -> str:
        return _cli(f"/ping {target} count=1")

    def ping_ok(self, runtime, edge: str, target: str) -> bool:
        from nika.net_env.verify import exec_or_empty

        output = exec_or_empty(runtime, edge, self.ping(target), timeout=15)
        return "received=1" in output


def _cli(command: str) -> str:
    from nika.service.lab.routeros_api import CLI_COMMAND

    return CLI_COMMAND.format(command=command)
