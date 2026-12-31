"""RouterOS IS-IS, tunnel, QoS/DSCP, VRF/VPN, and NAT fault operations."""

from __future__ import annotations

from collections.abc import Sequence

from nika.platforms.fault_ops_facets import SourceNat, TunnelPeer
from nika.platforms.routeros.fault_ops.base import (
    _DURATION,
    _UNITS,
    RouterOsFaultOpsBase,
)
from nika.platforms.routeros.parse import (
    routeros_connection_address_match,
    routeros_count,
)


class RouterOsIsisNatMixin(RouterOsFaultOpsBase):
    """IS-IS, WireGuard, QoS/DSCP, VRF/VPN, and source NAT ops for RouterOS."""

    _ISIS_LEVEL_TO_ROS = {
        "level-1": "l1",
        "level-1-2": "l1-2",
        "level-2-only": "l2",
    }
    _ISIS_LEVEL_FROM_ROS = {
        "l1": "level-1",
        "l1-2": "level-1-2",
        "l2": "level-2-only",
    }

    def tunnel_peer(self, interface: str) -> TunnelPeer:
        rows = self._rows(
            f"/interface/wireguard/peers/print terse where interface={interface}"
        )
        if not rows:
            raise ValueError(f"No WireGuard peer on {self.node}:{interface}")
        peer = rows[0]
        age = None
        if peer.get("last-handshake"):
            age = sum(
                float(amount) * _UNITS[unit]
                for amount, unit in _DURATION.findall(peer["last-handshake"])
            )
        allowed = tuple(a for a in peer.get("allowed-address", "").split(",") if a)
        return TunnelPeer(peer.get("public-key", ""), allowed, age)

    def set_tunnel_peer_public_key(self, interface: str, key: str) -> None:
        # Changing the key replaces the peer's session, as wg syncconf does.
        self._cli(
            f'/interface wireguard peers set [find interface={interface}] public-key="{key}"'
        )

    def set_tunnel_peer_allowed_addresses(
        self, interface: str, prefixes: list[str]
    ) -> None:
        self._cli(
            f"/interface wireguard peers set [find interface={interface}] "
            f"allowed-address={','.join(prefixes)}"
        )

    def _dscp_remarks(self, interface: str, from_dscp: int, to_dscp: int):
        return [
            row
            for row in self._rows(
                "/ip/firewall/mangle/print terse where action=change-dscp"
            )
            if row.get("out-interface") == interface
            and row.get("dscp") == str(from_dscp)
            and row.get("new-dscp") == str(to_dscp)
        ]

    def set_queue_bandwidth(self, name: str, rate_kbps: int, ceil_kbps: int) -> None:
        self._cli(
            f'/queue tree set [find name="{name}"] '
            f"limit-at={rate_kbps}k max-limit={ceil_kbps}k"
        )

    def queue_state(self, name: str) -> dict[str, int]:
        # get returns numeric rates; print abbreviates rates and wraps stats.
        fields = ("limit-at", "max-limit", "bytes", "packets", "dropped")
        output = self._cli(
            "; ".join(
                f':put [/queue tree get [find name="{name}"] {field}]'
                for field in fields
            )
        )
        rate, ceil, sent, packets, drops = (int(value) for value in output.split())
        return {
            "rate_kbps": rate // 1000,
            "ceil_kbps": ceil // 1000,
            "bytes": sent,
            "packets": packets,
            "drops": drops,
        }

    def add_dscp_remark(
        self, interface: str, source_prefix: str, from_dscp: int, to_dscp: int
    ) -> None:
        # Postrouting mangle runs before the queue-tree marks, as nft's mangle
        # hook runs before tc classification on Linux.
        self._cli(
            f"/ip firewall mangle add chain=postrouting src-address={source_prefix} "
            f"out-interface={interface} dscp={from_dscp} action=change-dscp "
            f"new-dscp={to_dscp} passthrough=yes "
            "place-before=[:pick [/ip firewall mangle find chain=postrouting] 0]"
        )

    def dscp_remark_present(self, interface: str, from_dscp: int, to_dscp: int) -> bool:
        return bool(self._dscp_remarks(interface, from_dscp, to_dscp))

    def remove_dscp_remark(self, interface: str, from_dscp: int, to_dscp: int) -> None:
        for row in self._dscp_remarks(interface, from_dscp, to_dscp):
            self._cli(
                "/ip firewall mangle remove [find action=change-dscp "
                f'src-address="{row.get("src-address")}"]'
            )

    def vrf_routes(self, vrf: str) -> list[str]:
        return [
            row["dst-address"]
            for row in self._rows(
                f"/routing/route/print terse where routing-table={vrf} and afi=ip"
            )
            if "dst-address" in row
        ]

    def vpn_import_targets(self, vrf: str) -> set[str]:
        rows = self._rows(f'/routing/bgp/vpn/print terse where vrf="{vrf}"')
        if len(rows) != 1:
            raise ValueError(f"Expected one BGP VPN policy for {self.node}:{vrf}")
        return set(filter(None, rows[0].get("import.route-targets", "").split(",")))

    def set_vpn_import_targets(self, vrf: str, targets: set[str]) -> None:
        self._cli(
            f'/routing bgp vpn set [find vrf="{vrf}"] '
            f'import.route-targets="{",".join(sorted(targets))}"'
        )

    def add_source_nat(
        self,
        source_prefix: str,
        to_address: str,
        *,
        protocol: str | None = None,
        to_ports: str | None = None,
    ) -> None:
        command = "/ip firewall nat add chain=srcnat"
        if protocol:
            command += f" protocol={protocol}"
        command += (
            f" src-address={source_prefix} action=src-nat to-addresses={to_address}"
        )
        if to_ports:
            command += f" to-ports={to_ports}"
        self._cli(
            command + " place-before=[:pick [/ip firewall nat find chain=srcnat] 0]"
        )

    def source_nat_rules(self) -> list[SourceNat]:
        return [
            SourceNat(
                row.get("src-address", ""),
                row.get("to-addresses", ""),
                row.get("to-ports"),
                row.get("protocol"),
            )
            for row in self._rows("/ip/firewall/nat/print terse where chain=srcnat")
        ]

    def clear_nat_mappings(self, address: str) -> None:
        self._cli(
            "/ip firewall connection remove [find protocol=tcp and "
            f"({routeros_connection_address_match('reply-dst-address', address)})]; "
            "/ip firewall connection remove [find protocol=tcp and "
            f"({routeros_connection_address_match('dst-address', address)})]"
        )

    def nat_mapping_count(self, address: str) -> int:
        return routeros_count(
            self._cli(
                "/ip/firewall/connection/print count-only where protocol=tcp and "
                f"({routeros_connection_address_match('reply-dst-address', address)})"
            )
        )

    def isis_metric_style(self) -> str:
        values = {
            row.get("metric-type")
            for row in self._rows("/routing/isis/instance/print terse")
            if row.get("metric-type")
        }
        if len(values) != 1:
            raise ValueError(
                f"No single IS-IS metric-type on RouterOS router {self.node!r}"
            )
        value = str(next(iter(values)))
        # RouterOS names old-style (narrow) metrics ``old``.
        return "narrow" if value == "old" else value

    def set_isis_metric_style(self, style: str) -> None:
        ros_style = "old" if style == "narrow" else style
        self._cli(f"/routing isis instance set [find] metric-type={ros_style}")

    def isis_level(self) -> str:
        values = {
            row.get("levels")
            for row in self._rows("/routing/isis/interface-template/print terse")
            if row.get("levels")
        }
        if len(values) != 1:
            raise ValueError(
                f"No single IS-IS interface level on RouterOS router {self.node!r}"
            )
        value = str(next(iter(values)))
        return self._ISIS_LEVEL_FROM_ROS.get(value, value)

    def set_isis_level(
        self, level: str, *, saved_config: Sequence[str] | None = None
    ) -> tuple[str, ...]:
        del saved_config
        ros_level = self._ISIS_LEVEL_TO_ROS.get(level)
        if ros_level is None:
            raise ValueError(f"Unsupported IS-IS level {level!r}")
        new_metric = {"l1": "ptp.l1.metric", "l2": "ptp.l2.metric"}.get(ros_level)
        old_metrics = [
            key for key in ("ptp.l1.metric", "ptp.l2.metric") if key != new_metric
        ]
        for row in self._rows("/routing/isis/interface-template/print terse"):
            iface = row.get("interfaces")
            if not iface:
                continue
            selector = f'[find interfaces="{iface}"]'
            metric = row.get("ptp.l1.metric") or row.get("ptp.l2.metric")
            for key in old_metrics:
                if row.get(key):
                    self._cli(f"/routing isis interface-template set {selector} !{key}")
            parts = [f"levels={ros_level}"]
            if metric and new_metric:
                parts.append(f"{new_metric}={metric}")
            self._cli(
                f"/routing isis interface-template set {selector} {' '.join(parts)}"
            )
        return ()
