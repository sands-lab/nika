"""RouterOS BGP fault operations."""

from __future__ import annotations

import ipaddress
import itertools
import re

from nika.net_env.utils.routeros.fault_ops.base import RouterOsFaultOpsBase
from nika.net_env.utils.routeros.parse import (
    routeros_bgp_open_rejections,
    routeros_bgp_received_notification,
    routeros_established_bgp_peers,
    routeros_filter_rules,
    routeros_terse_rows,
)
from nika.net_env.vendor_validation import routeros_bgp_table

_BGP_PORT_RULES = tuple(
    (chain, port)
    for chain in ("input", "forward", "output")
    for port in ("dst-port", "src-port")
)
# Route filter chains that BGP sessions name but no rule defines.
_UNDEFINED_IN_CHAIN = "bgp-in"
_UNDEFINED_OUT_CHAIN = "bgp-out"


class RouterOsBgpMixin(RouterOsFaultOpsBase):
    """BGP session, route origination, policy, and transport filter ops for RouterOS."""

    def _reset_connections(
        self, names: list[str] | None = None, *, before_enable: str = ""
    ) -> None:
        # Without a pause RouterOS keeps the sessions it would reset.
        selector = (
            "[find]"
            if names is None
            else "[find " + " or ".join(f'name="{n}"' for n in names) + "]"
        )
        self._cli(
            f"/routing bgp connection disable {selector}; :delay 2s; "
            + (f"{before_enable}; " if before_enable else "")
            + f"/routing bgp connection enable {selector}"
        )

    def bgp_asn(self) -> int:
        values = {
            row.get("as") for row in self._rows("/routing/bgp/instance/print terse")
        }
        asn = next(iter(values), None)
        if len(values) != 1 or asn is None or not str(asn).isdigit():
            raise ValueError(f"No single BGP AS on RouterOS router {self.node!r}")
        return int(asn)

    def bgp_table(self) -> dict[str, list[dict]]:
        return routeros_bgp_table(
            self._cli("/routing/route/print detail where bgp and afi=ip")
        )

    def bgp_prefix_paths(self, prefix: str) -> list[dict]:
        prefix = str(ipaddress.IPv4Network(prefix))
        table = routeros_bgp_table(
            self._cli(
                "/routing/route/print detail where bgp and afi=ip "
                f'and dst-address="{prefix}"'
            )
        )
        return table.get(prefix, [])

    def set_bgp_asn(self, asn: int) -> None:
        self._cli(f"/routing bgp instance set [find] as={int(asn)}")

    def _origin_lists(self) -> set[str]:
        rows = self._rows("/routing/bgp/connection/print terse")
        return {row["output.network"] for row in rows if row.get("output.network")}

    def _exported_vrfs(self) -> dict[str, list[str]]:
        """VRFs whose connected LANs BGP VPN exports, with those LANs."""
        exported = {}
        for row in self._rows("/routing/bgp/vpn/print terse"):
            if "connected" not in row.get("export.redistribute", ""):
                continue
            vrf = row["vrf"]
            exported[vrf] = [
                route["dst-address"]
                for route in self._rows(
                    f"/routing/route/print terse where routing-table={vrf} "
                    "and connect and afi=ip"
                )
            ]
        return exported

    def bgp_networks(self) -> list[str]:
        networks = [
            row["address"]
            for name in sorted(self._origin_lists())
            for row in self._rows(
                f'/ip/firewall/address-list/print terse where list="{name}"'
            )
        ]
        networks += [p for lans in self._exported_vrfs().values() for p in lans]
        return sorted(set(networks))

    def withdraw_bgp_network(self, prefix: str) -> None:
        for name in self._origin_lists():
            self._cli(
                "/ip firewall address-list remove "
                f'[find list="{name}" address="{prefix}"]'
            )
        for vrf, lans in self._exported_vrfs().items():
            if prefix in lans:
                # A business VRF exports exactly its connected LAN.
                self._cli(
                    f'/routing bgp vpn unset [find vrf="{vrf}"] export.redistribute'
                )

    def bgp_established_peers(self) -> set[str]:
        return routeros_established_bgp_peers(
            self._cli("/routing/bgp/session/print terse where established=yes")
        )

    def reset_bgp_session(self, peer: str) -> None:
        names = [
            row["name"]
            for row in self._rows("/routing/bgp/connection/print terse")
            if row.get("remote.address", "").split("@")[0].split("/")[0] == peer
        ]
        if names:
            self._cli(
                f'/routing bgp session clear [find where remote.address="{peer}"] flag=limit-exceeded'
            )
            self._reset_connections(names)

    def _bgp_session_output(self, peer: str) -> str:
        return self._cli(
            f'/routing/bgp/session/print terse where remote.address="{ipaddress.IPv4Address(peer)}"'
        )

    def bgp_received_prefix_count(self, peer: str) -> int:
        rows = routeros_terse_rows(self._bgp_session_output(peer))
        if len(rows) != 1 or not rows[0].get("prefix-count", "").isdigit():
            raise ValueError(
                f"RouterOS omitted received prefix count for {peer}: {rows}"
            )
        return int(rows[0]["prefix-count"])

    def bgp_accepted_prefix_count(self, peer: str) -> int:
        peer = str(ipaddress.IPv4Address(peer))
        rows = self._rows(
            "/routing/route/print terse where bgp and afi=ip and !filtered"
        )
        return len(
            {
                row["dst-address"]
                for row in rows
                if row.get("belongs-to", "").split("@", 1)[0] == f"bgp-IP-{peer}"
                and "dst-address" in row
            }
        )

    def _bgp_connection(self, peer: str) -> dict[str, str]:
        peer = str(ipaddress.IPv4Address(peer))
        connections = [
            row
            for row in self._rows("/routing/bgp/connection/print terse")
            if row.get("remote.address", "").split("@")[0].split("/")[0] == peer
        ]
        if len(connections) != 1:
            raise ValueError(f"No single BGP connection to {peer} on {self.node!r}")
        return connections[0]

    def set_bgp_ipv4_unicast(self, peer: str, enabled: bool) -> None:
        connection = self._bgp_connection(peer)
        families = set(filter(None, connection.get("afi", "ip").split(",")))
        if enabled:
            families.add("ip")
        else:
            families.discard("ip")
        # Keep a non-IPv4 family when IPv4 was the only configured family.
        afi = ",".join(sorted(families or {"ipv6"}))
        self._reset_connections(
            [connection["name"]],
            before_enable=(
                f'/routing bgp connection set [find name="{connection["name"]}"] '
                f"afi={afi}"
            ),
        )

    def restore_bgp_ipv4_unicast(self, peer: str, configuration: str) -> None:
        connection = self._bgp_connection(peer)
        self._reset_connections(
            [connection["name"]],
            before_enable=(
                f'/routing bgp connection set [find name="{connection["name"]}"] '
                f"afi={configuration}"
            ),
        )

    def bgp_ipv4_unicast_status(self, peer: str) -> dict:
        peer = str(ipaddress.IPv4Address(peer))
        connection = self._bgp_connection(peer)
        sessions = [
            row
            for row in self._rows(
                "/routing/bgp/session/print terse where established=yes"
            )
            if row.get("remote.address", "").split("@")[0] == peer
        ]
        if len(sessions) > 1:
            raise ValueError(f"Ambiguous BGP session to {peer} on {self.node!r}")
        session = sessions[0] if len(sessions) == 1 else {}
        count = session.get("prefix-count", "")
        if session and not count.isdigit():
            raise ValueError(f"Unreadable BGP prefix count for {peer} on {self.node!r}")
        configured = set(connection.get("afi", "ip").split(","))
        local = set(session.get("local.afi", "").split(","))
        remote = set(session.get("remote.afi", "").split(","))
        return {
            "configuration": connection.get("afi", "ip"),
            "configured": "ip" in configured,
            "negotiated": "ip" in local & remote,
            "state": "Established" if session else "NotEstablished",
            "received_prefix_count": int(count) if session else 0,
        }

    def bgp_prefix_limit(self, peer: str) -> int | None:
        rows = self._rows(
            f'/routing/bgp/connection/print terse where remote.address="{ipaddress.IPv4Address(peer)}"'
        )
        if len(rows) != 1:
            raise ValueError(f"No single BGP connection to {peer}")
        value = rows[0].get("input.limit-process-routes-ipv4")
        return int(value) if value else None

    def set_bgp_prefix_limit(self, peer: str, limit: int) -> None:
        self._cli(
            f'/routing bgp connection set [find where remote.address="{ipaddress.IPv4Address(peer)}"] input.limit-process-routes-ipv4={int(limit)}'
        )

    def bgp_prefix_limit_exceeded(self, peer: str) -> bool:
        output = self._bgp_session_output(peer)
        return bool(re.search(r"(?:^|\s)limit-exceeded(?:\s|$)", output))

    def bgp_last_notification(self, peer: str) -> str | None:
        return routeros_bgp_received_notification(self._bgp_session_output(peer))

    def bgp_open_rejections(self, peer: str) -> list[str]:
        # Rejections before Established appear in the log, not the session table.
        return routeros_bgp_open_rejections(
            self._cli('/log/print without-paging where topics~"bgp"'),
            str(ipaddress.IPv4Address(peer)),
        )

    def permit_bgp_prefixes(self, prefix: str, length: int) -> None:
        chains = {
            row[key]
            for row in self._rows("/routing/bgp/connection/print terse")
            for key in ("input.filter", "output.filter-chain")
            if row.get(key)
        }
        commands = [
            f'/routing filter rule add chain="{chain}" '
            f'rule="if (dst in {ipaddress.ip_network(prefix)} && dst-len == {int(length)}) {{ accept; }}" '
            f'place-before=[:pick [/routing filter rule find where chain="{chain}"] 0]'
            for chain in sorted(chains)
        ]
        if not commands:
            raise ValueError(f"No bound BGP filters on {self.node}")
        self._cli("; ".join(commands))

    def advertise_bgp_prefixes(self, prefixes: list[str]) -> None:
        lists = self._origin_lists()
        if not lists:
            raise ValueError(f"No BGP origin list on {self.node}")
        self._cli(
            "; ".join(
                command
                for prefix in prefixes
                for command in [
                    f"/ip route add dst-address={ipaddress.ip_network(prefix)} blackhole",
                    *(
                        f'/ip firewall address-list add list="{name}" address={ipaddress.ip_network(prefix)}'
                        for name in sorted(lists)
                    ),
                ]
            )
        )

    def has_bgp_route(self, prefix: str) -> bool:
        return bool(self.bgp_prefix_paths(prefix))

    def set_bgp_password(self, peer: str, password: str | None) -> None:
        peer = str(ipaddress.ip_address(peer))
        self._cli(
            f'/routing bgp connection set [find remote.address="{peer}"] '
            f'tcp-md5-key="{password or ""}"'
        )

    def bgp_password_configured(self, peer: str) -> bool:
        peer = str(ipaddress.ip_address(peer))
        output = self._cli(
            ":put ([:len [/routing bgp connection get "
            f'[find remote.address="{peer}"] tcp-md5-key]] > 0)'
        )
        value = output.strip()
        if value not in {"true", "false"}:
            raise ValueError(
                f"Unreadable BGP password state for {peer} on {self.node!r}"
            )
        return value == "true"

    def bgp_received_prefixes(self, peer: str) -> set[str]:
        peer = str(ipaddress.ip_address(peer))
        rows = self._rows("/routing/route/print terse where bgp and afi=ip")
        return {
            row["dst-address"]
            for row in rows
            if row.get("belongs-to", "").split("@", 1)[0] == f"bgp-IP-{peer}"
            and "dst-address" in row
        }

    def remote_bgp_prefixes(self) -> list[str]:
        def prefixes(query: str) -> set[str]:
            return {
                row["dst-address"] for row in self._rows(query) if "dst-address" in row
            }

        # A VRF router also learns routes for LANs it serves in another table.
        return sorted(
            prefixes("/routing/route/print terse where bgp and active and afi=ip")
            - prefixes("/routing/route/print terse where connect and afi=ip")
        )

    def _import_prefix_rules(self) -> dict[str, tuple[str, str, int]]:
        chains = {
            row["input.filter"]
            for row in self._rows("/routing/bgp/connection/print terse")
            if row.get("input.filter")
        }
        rules = {}
        for row in routeros_filter_rules(
            self._cli("/routing/filter/rule/print terse where !disabled")
        ):
            chain, rule = row.get("chain"), row.get("rule", "")
            if chain not in chains:
                continue
            match = re.fullmatch(
                r"if \(dst (in|==) (\d+\.\d+\.\d+\.\d+/\d+)"
                r"(?: && dst-len <= (\d+))?\) \{ ([^{}]*accept;) \}",
                rule,
            )
            if not match:
                continue
            operator, prefix, length, _action = match.groups()
            network = ipaddress.ip_network(prefix)
            if operator == "in" and length is None:
                continue
            rules[chain] = (rule, str(network), int(length or network.prefixlen))
        return rules

    def bgp_import_prefix_ranges(self) -> dict[str, tuple[str, int]]:
        return {k: (p, n) for k, (_rule, p, n) in self._import_prefix_rules().items()}

    def set_bgp_import_prefix_range(
        self, name: str, prefix: str, maximum_length: int
    ) -> None:
        rule, existing, _length = self._import_prefix_rules()[name]
        network = ipaddress.ip_network(prefix)
        if existing != str(network) or not network.prefixlen <= maximum_length <= 32:
            raise ValueError("Invalid BGP import prefix range")
        condition = (
            f"dst == {network}"
            if maximum_length == network.prefixlen
            else f"dst in {network} && dst-len <= {int(maximum_length)}"
        )
        updated = re.sub(r"(?<=if \().*?(?=\))", condition, rule, count=1)
        self._cli(
            f'/routing filter rule set [find chain="{name}" rule="{rule}"] '
            f'rule="{updated}"; '
            "/routing bgp session refresh [find] afi=ip"
        )

    def originate_bgp_prefix(self, prefix: str) -> None:
        net = ipaddress.ip_network(prefix, strict=False)
        # ISP routers keep their own prefixes on ``lo1``.
        used = {row.get("name") for row in self._rows("/interface/print terse")}
        bridge = next(
            name for n in itertools.count(1) if (name := f"lo{n}") not in used
        )
        self._cli(f"/interface bridge add name={bridge} protocol-mode=none")
        self._undo_commands.append(f'/interface bridge remove [find name="{bridge}"]')
        # Originate in the BGP instance's table: its VRF, or main.
        vrf = next(
            (
                row["vrf"]
                for row in self._rows("/routing/bgp/instance/print terse")
                if row.get("vrf")
            ),
            None,
        )
        if vrf:
            members = self._cli(f':put [/ip vrf get [find name="{vrf}"] interfaces]')
            members = members.strip().replace(";", ",")
            update = f'/ip vrf set [find name="{vrf}"] interfaces={members}'
            self._undo_commands.insert(0, update)
            self._cli(f"{update},{bridge}")
        self._cli(
            f"/ip address add address={next(net.hosts())}/{net.prefixlen} "
            f"interface={bridge}"
        )
        # A connected bridge route resolves other addresses with ARP rather
        # than delivering them locally. Match FRR's local-prefix delivery;
        # connection tracking preserves the requested address on replies.
        self._cli(
            f"/ip firewall nat add chain=dstnat dst-address={net} action=redirect"
        )
        lists = self._origin_lists()
        name = next(iter(lists)) if len(lists) == 1 else "BGP-NETWORKS"
        self._cli(f"/ip firewall address-list add list={name} address={net}")
        if not lists:
            self._cli(f"/routing bgp connection set [find] output.network={name}")
        # An export filter that admits only the router's own prefixes would
        # keep the hijack in; the misconfiguration admits it there too.
        chains = {
            row["output.filter-chain"]
            for row in self._rows("/routing/bgp/connection/print terse")
            if row.get("output.filter-chain")
        }
        for chain in sorted(chains):
            self._cli(
                f"/routing filter rule add chain={chain} "
                f'rule="if (dst == {net}) {{ accept; }}" '
                f'place-before=[:pick [/routing filter rule find chain="{chain}"] 0]'
            )

    def bgp_advertised_to(self, prefix: str) -> list[str]:
        return sorted(
            row["peer"]
            for row in self._rows("/routing/bgp/advertisements/print terse")
            if row.get("dst") == prefix and "peer" in row
        )

    def _ebgp_connections(self) -> list[dict[str, str]]:
        return [
            row
            for row in self._rows("/routing/bgp/connection/print terse")
            if row.get("local.role") == "ebgp"
        ]

    def _refresh_bgp_policy(self, peer: str) -> None:
        address = str(ipaddress.IPv4Address(peer))
        for operation in ("refresh", "resend"):
            self._cli(
                f'/routing bgp session {operation} [find where remote.address="{address}"] afi=ip'
            )

    def drop_bgp_session_policy(self, peer: str | None = None) -> None:
        # RouterOS rejects every route that a filter chain without rules sees,
        # so naming a chain that does not exist rejects the whole session.
        rows = self._ebgp_connections()
        if peer is not None:
            connection = self._bgp_connection(peer)
            if connection not in rows:
                raise ValueError(f"Not an eBGP peer: {peer}")
            rows = [connection]
        names = [row["name"] for row in rows]
        if names:
            selector = "[find " + " or ".join(f'name="{n}"' for n in names) + "]"
            self._cli(
                f"/routing bgp connection set {selector} "
                f"input.filter={_UNDEFINED_IN_CHAIN} "
                f"output.filter-chain={_UNDEFINED_OUT_CHAIN}"
            )
            for row in rows:
                self._refresh_bgp_policy(row["remote.address"].split("/")[0])

    def bgp_session_policy_dropped(self, peer: str | None = None) -> bool:
        def defined(chain: str) -> bool:
            if not chain:
                return True  # no filter: RouterOS accepts every route
            count = self._cli(
                f'/routing/filter/rule/print count-only where chain="{chain}"'
            )
            if not count.strip().isdigit():
                raise ValueError(f"Unreadable BGP filter count on {self.node!r}")
            return int(count.strip()) > 0

        rows = self._ebgp_connections()
        if peer is not None:
            connection = self._bgp_connection(peer)
            rows = [row for row in rows if row == connection]
        return bool(rows) and all(
            not defined(row.get("input.filter", ""))
            and not defined(row.get("output.filter-chain", ""))
            for row in rows
        )

    def restore_bgp_session_policy(self, saved: str, peer: str) -> bool:
        connection = self._bgp_connection(peer)
        before = next(
            row
            for line in saved.splitlines()
            if line.startswith("/routing bgp connection add ")
            for row in routeros_terse_rows(line)
            if row.get("name") == connection["name"]
        )
        fields = ("input.filter", "output.filter-chain")
        bindings = " ".join(f'{key}="{before.get(key, "")}"' for key in fields)
        self._cli(
            f'/routing bgp connection set [find name="{connection["name"]}"] {bindings}'
        )
        self._refresh_bgp_policy(peer)
        after = self._bgp_connection(peer)
        return all(after.get(key, "") == before.get(key, "") for key in fields)

    def block_bgp_transport(self) -> None:
        for chain, port in _BGP_PORT_RULES:
            self._cli(
                f"/ip firewall filter add chain={chain} protocol=tcp {port}=179 action=drop"
            )
        self._reset_connections()

    def bgp_transport_blocked(self) -> bool:
        rules = self._filter_rules()
        return all(
            any(
                row.get("chain") == chain
                and row.get("protocol") == "tcp"
                and row.get(port) == "179"
                and row.get("action") == "drop"
                for row in rules
            )
            for chain, port in _BGP_PORT_RULES
        )
