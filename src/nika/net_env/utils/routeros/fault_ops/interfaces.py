"""RouterOS interface, static route, and ICMP filter fault operations."""

from __future__ import annotations

import re

from nika.net_env.utils.routeros.common import bridge_member_command
from nika.net_env.utils.routeros.fault_ops.base import RouterOsFaultOpsBase
from nika.net_env.utils.routeros.parse import routeros_count

_FILTER_CHAINS = ("input", "forward", "output")


class RouterOsInterfacesMixin(RouterOsFaultOpsBase):
    """Interface, addressing, MTU, blackhole route, and ICMP filter ops for RouterOS."""

    def block_icmp_frag_needed(self) -> None:
        for chain in _FILTER_CHAINS:
            self._cli(
                f"/ip firewall filter add chain={chain} protocol=icmp "
                "icmp-options=3:4 action=drop"
            )

    def icmp_frag_needed_blocked(self) -> bool:
        chains = {
            row.get("chain")
            for row in self._filter_rules()
            if row.get("protocol") == "icmp"
            and row.get("icmp-options") == "3:4"
            and row.get("action") == "drop"
        }
        return set(_FILTER_CHAINS) <= chains

    def ipv4_addresses(self) -> set[str]:
        return {
            row["address"].split("/")[0]
            for row in self._rows("/ip/address/print terse")
            if "address" in row
        }

    def add_blackhole_route(self, prefix: str) -> None:
        tables = {
            row.get("routing-table", "main")
            for row in self._rows(
                f"/routing/route/print terse where dst-address={prefix} and active"
            )
        }
        for table in sorted(tables | {"main"}):
            self._cli(
                f"/ip route add dst-address={prefix} blackhole routing-table={table}"
            )

    def blackhole_routes(self) -> list[str]:
        return sorted(
            {
                row["dst-address"]
                for row in self._rows("/ip/route/print terse where blackhole")
                if "dst-address" in row
            }
        )

    def route_interface(self, prefix: str) -> str | None:
        for row in self._rows(
            f"/routing/route/print terse where dst-address={prefix} and active"
        ):
            gateway = row.get("immediate-gw", "")
            if "%" in gateway:
                return gateway.split("%", 1)[1]
        return None

    def interface_up(self, interface: str) -> bool:
        return (
            routeros_count(
                self._cli(
                    f"/interface/print count-only where name={self._port(interface)} "
                    "and running"
                )
            )
            > 0
        )

    def reattach_interface(self, interface: str) -> None:
        # A converted router's link reaches the VM through a container bridge
        # that the interface left; the carrier watcher then restores the NIC.
        net_env = getattr(self.runtime, "_net_env", None)
        if self.node in (getattr(net_env, "native_routers", None) or {}):
            self.runtime.exec(self.node, bridge_member_command(interface))

    def set_interface_mtu(self, interface: str, mtu: int) -> None:
        # The container link only carries the VM's frames; the router port
        # must know the MTU to fragment or send ICMP Fragmentation Needed.
        self.runtime.exec(self.node, f"ip link set dev {interface} mtu {int(mtu)}")
        self._cli(
            f"/interface ethernet set [find name={self._port(interface)}] mtu={int(mtu)}"
        )

    def interface_mtu(self, interface: str) -> int | None:
        rows = self._rows(f"/interface/print terse where name={self._port(interface)}")
        value = rows[0].get("mtu") if rows else None
        native = int(value) if value and value.isdigit() else None
        # Both the router port and its container link must carry it.
        link = re.search(
            r"\bmtu\s+(\d+)\b",
            self.runtime.exec(self.node, f"ip -o link show dev {interface}"),
        )
        return native if link and native == int(link[1]) else None

    def interface_addresses(self, interface: str) -> list[str]:
        return sorted(
            row["address"]
            for row in self._rows(
                f"/ip/address/print terse where interface={self._port(interface)}"
            )
            if "address" in row
        )

    def remove_interface_address(self, interface: str, address: str) -> None:
        self._cli(f'/ip address remove [find address="{address}"]')
