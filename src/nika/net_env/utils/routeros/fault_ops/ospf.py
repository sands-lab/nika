"""RouterOS OSPF fault operations."""

from __future__ import annotations

import ipaddress
import re

from nika.failures.support.router_ops import OspfNeighbor
from nika.net_env.utils.routeros.fault_ops.base import (
    _DURATION,
    _UNITS,
    RouterOsFaultOpsBase,
)
from nika.net_env.utils.routeros.parse import routeros_terse_rows

# OSPF only reaches or leaves the router itself.
_OSPF_CHAINS = ("input", "output")


class RouterOsOspfMixin(RouterOsFaultOpsBase):
    """OSPFv2 area, neighbor, template, timer, and filter ops for RouterOS."""

    _OSPF_TYPE_TO_ROS = {
        "broadcast": "broadcast",
        "point-to-point": "ptp",
        "non-broadcast": "nbma",
    }
    _OSPF_TYPE_FROM_ROS = {
        "broadcast": "broadcast",
        "ptp": "point-to-point",
        "nbma": "non-broadcast",
    }

    def _ospf_area_name(self, area: str) -> str:
        names = [
            row["name"]
            for row in self._rows("/routing/ospf/area/print terse")
            if row.get("area-id") == area
        ]
        if len(names) != 1:
            raise ValueError(f"No single OSPF area {area} on {self.node!r}")
        return names[0]

    def ospf_area_ranges(self, area: str) -> dict[str, bool]:
        name = self._ospf_area_name(area)
        return {
            row["prefix"]: row.get("advertise", "yes") == "no"
            for row in self._rows("/routing/ospf/area/range/print terse")
            if row.get("area") == name
        }

    def set_ospf_area_ranges(
        self, area: str, prefixes: list[str], suppress: bool
    ) -> None:
        name = self._ospf_area_name(area)
        lines = [
            f'/routing ospf area range add area="{name}" prefix={ipaddress.IPv4Network(p)} advertise=no'
            if suppress
            else f'/routing ospf area range remove [find where area="{name}" and prefix="{ipaddress.IPv4Network(p)}"]'
            for p in prefixes
        ]
        if lines:
            self._cli("; ".join(lines))

    def ospf_summary_lsa_ids(self, area: str) -> set[str]:
        name = self._ospf_area_name(area)
        return {
            row["id"]
            for row in self._rows("/routing/ospf/lsa/print terse")
            if row.get("area") in {name, area}
            and row.get("type") in {"summary-network", "inter-area-prefix"}
            and int(row.get("age", "3600")) < 3600
        }

    def ospf_neighbors(self) -> list[OspfNeighbor]:
        return [
            OspfNeighbor(
                row["router-id"],
                row["address"],
                re.split(r"[%@,]", row.get("interface") or row.get("iface") or "")[0],
                row.get("state", ""),
            )
            for row in self._rows("/routing/ospf/neighbor/print terse")
            if "router-id" in row and "address" in row
        ]

    def ospf_bindings(self) -> dict[str, tuple[str, ...]]:
        addresses = self._rows("/ip/address/print terse")
        bindings = {}
        for row in self._ospf_templates():
            ports = {name for name in row.get("interfaces", "").split(",") if name}
            networks = [
                ipaddress.ip_network(prefix, strict=False)
                for prefix in row.get("networks", "").split(",")
                if prefix
            ]
            for address in addresses:
                if any(
                    ipaddress.ip_interface(address["address"]).ip in network
                    for network in networks
                ):
                    ports.add(address["interface"])
            bindings[row["id"]] = tuple(sorted(ports))
        return bindings

    def remove_ospf_binding(self, binding: str) -> None:
        if not re.fullmatch(r"\*[0-9A-Fa-f]+", binding):
            raise ValueError("OSPF interface template has no stable ID")
        self._cli(f"/routing ospf interface-template remove {binding}")

    def ospf_router_id(self) -> str | None:
        rows = self._rows(
            "/routing/ospf/instance/print terse where version=2 and !disabled"
        )
        return rows[0].get("router-id") if len(rows) == 1 else None

    def ospf_router_lsa_ids(self) -> set[str]:
        return {
            row["originator"]
            for row in self._rows("/routing/ospf/lsa/print terse where type=router")
            if "originator" in row
        }

    def ospf_neighbor_ids(self) -> set[str]:
        return {
            row["router-id"]
            for row in self._rows("/routing/ospf/neighbor/print terse")
            if "router-id" in row
        }

    def set_ospf_router_id(self, router_id: str) -> None:
        self._cli(
            f"/routing ospf instance set [find version=2] router-id={ipaddress.IPv4Address(router_id)}; "
            "/routing ospf instance disable [find version=2]; :delay 2s; "
            "/routing ospf instance enable [find version=2]"
        )

    def ospf_routes(self) -> set[str]:
        return {
            row["dst-address"]
            for row in self._rows(
                "/routing/route/print terse where ospf and active and afi=ip"
            )
            if "dst-address" in row
        }

    def connected_routes(self) -> set[str]:
        return {
            row["dst-address"]
            for row in self._rows(
                "/routing/route/print terse where connect and active and afi=ip"
            )
            if "dst-address" in row
        }

    def ospf_interface_areas(self) -> list[str]:
        areas = {
            row["name"]: row["area-id"]
            for row in self._rows("/routing/ospf/area/print terse")
            if "name" in row and "area-id" in row
        }
        return [
            areas.get(row.get("area", ""), row.get("area", ""))
            for row in self._rows("/routing/ospf/interface-template/print terse")
        ]

    def renumber_ospf_area(self, area: str, new_area: str) -> None:
        # RouterOS keeps the established neighbors of a reconfigured area, so
        # the instance restarts to run the new area ID, as a restarted FRR
        # daemon runs an edited configuration.
        self._cli(
            f'/routing ospf area set [find where area-id="{area}"] '
            f'area-id="{new_area}"; /routing ospf instance disable [find]; '
            ":delay 2s; /routing ospf instance enable [find]"
        )

    def ospf_interfaces(self) -> list[str]:
        rows = self._rows("/routing/ospf/interface/print terse")
        return sorted(
            name
            for row in rows
            if (name := self._container_interface(row.get("interface", "")))
        )

    def ospf_neighbor_interfaces(self) -> list[str]:
        rows = self._rows("/routing/ospf/neighbor/print terse")
        return sorted(
            name
            for row in rows
            if row.get("state", "").lower() == "full"
            and (name := self._container_interface(row.get("interface", "")))
        )

    def remove_ospf_interface(self, interface: str) -> None:
        port = self._port(interface)
        addresses = [
            ipaddress.ip_interface(a).ip for a in self.interface_addresses(interface)
        ]
        for row in self._rows("/routing/ospf/interface-template/print terse"):
            ports = row.get("interfaces", "").split(",")
            networks = [n for n in row.get("networks", "").split(",") if n]
            if port in ports:
                selector = f'interfaces="{row["interfaces"]}"'
            elif any(
                ip in ipaddress.ip_network(n) for n in networks for ip in addresses
            ):
                selector = f'networks="{row["networks"]}"'
            else:
                continue
            self._cli(
                f"/routing ospf interface-template remove [find where {selector}]"
            )
            return
        raise ValueError(f"No OSPF interface template covers {self.node}:{interface}")

    def block_ospf(self) -> None:
        for chain in _OSPF_CHAINS:
            self._cli(
                f"/ip firewall filter add chain={chain} protocol=ospf action=drop"
            )

    def ospf_blocked(self) -> bool:
        chains = {
            row.get("chain")
            for row in self._filter_rules()
            if row.get("protocol") == "ospf" and row.get("action") == "drop"
        }
        return set(_OSPF_CHAINS) <= chains

    def _ospf_templates(self) -> list[dict[str, str]]:
        # Terse output omits internal IDs. Prefix each row with its find ID.
        output = self._cli(
            ":foreach templateId in=[/routing ospf interface-template find where !disabled] do={"
            ':put (".id=" . $templateId); '
            "/routing ospf interface-template print terse from=$templateId}"
        )
        parts = re.split(r"(?m)^\.id=(\*[0-9A-Fa-f]+)\s*\r?$", output)
        rows = []
        for template_id, terse in zip(parts[1::2], parts[2::2], strict=True):
            for row in routeros_terse_rows(terse):
                rows.append({**row, "id": template_id})
        return rows

    def _ospf_template(self, interface: str) -> dict[str, str]:
        port = self._port(interface)
        addresses = [
            ipaddress.ip_interface(cidr).ip
            for cidr in self.interface_addresses(interface)
        ]
        for row in self._ospf_templates():
            if row.get("disabled") == "yes":
                continue
            names = row.get("interfaces", "").split(",")
            networks = row.get("networks", "").split(",")
            if port in names or any(
                address in ipaddress.ip_network(network, strict=False)
                for network in networks
                if network
                for address in addresses
            ):
                if not re.fullmatch(r"\*[0-9A-Fa-f]+", row.get("id", "")):
                    raise RuntimeError("OSPF interface template has no stable ID")
                return row
        raise RuntimeError(f"No OSPF interface template for {interface} on {self.node}")

    def ospf_network_type(self, interface: str) -> str:
        row = self._ospf_template(interface)
        raw = row.get("type") or "broadcast"
        return self._OSPF_TYPE_FROM_ROS.get(raw, raw)

    def ospf_interface_area_type(self, interface: str) -> tuple[str, str]:
        name = self._ospf_template(interface)["area"]
        rows = self._rows(f'/routing/ospf/area/print terse where name="{name}"')
        if len(rows) != 1 or "area-id" not in rows[0]:
            raise RuntimeError(f"No single OSPF area {name} on {self.node}")
        return rows[0]["area-id"], rows[0].get("type", "default").replace(
            "default", "normal"
        )

    def set_ospf_interface_area_type(self, interface: str, area_type: str) -> None:
        if area_type not in {"normal", "stub"}:
            raise ValueError(f"Unsupported OSPF area type: {area_type}")
        name = self._ospf_template(interface)["area"]
        areas = self._rows(f'/routing/ospf/area/print terse where name="{name}"')
        if len(areas) != 1 or "instance" not in areas[0]:
            raise RuntimeError(
                f"No single OSPF instance for area {name} on {self.node}"
            )
        instance = areas[0]["instance"]
        value = "default" if area_type == "normal" else "stub"
        # RouterOS retains Full neighbors after an area-type edit. Restart the
        # owning instance so its Hellos use the new ExternalRoutingCapability.
        self._cli(
            f'/routing ospf area set [find where name="{name}"] type={value}; '
            f'/routing ospf instance disable [find where name="{instance}"]; '
            f':delay 2s; /routing ospf instance enable [find where name="{instance}"]'
        )

    def _ospf_single_interface_template(self, interface: str) -> dict[str, str]:
        row = self._ospf_template(interface)
        template_id = row["id"]
        port = self._port(interface)
        ports = {name for name in row.get("interfaces", "").split(",") if name}
        networks = [
            ipaddress.ip_network(network, strict=False)
            for network in row.get("networks", "").split(",")
            if network
        ]
        if networks:
            for address in self._rows("/ip/address/print terse"):
                ip = ipaddress.ip_interface(address["address"]).ip
                if any(ip in network for network in networks):
                    ports.add(address["interface"])
        if ports != {port}:
            # A preceding copy does not rebind existing RouterOS OSPF interfaces.
            # Reject shared bindings before changing any other adjacency.
            raise RuntimeError(
                f"OSPF template {template_id} on {self.node} covers other interfaces: "
                f"{', '.join(sorted(ports - {port}))}"
            )
        return row

    def set_ospf_network_type(self, interface: str, network_type: str) -> None:
        template_id = self._ospf_single_interface_template(interface)["id"]
        ros_type = self._OSPF_TYPE_TO_ROS.get(network_type, network_type)
        self._cli(f"/routing ospf interface-template set {template_id} type={ros_type}")

    def ospf_interface_timers(self, interface: str) -> tuple[int, int]:
        row = self._ospf_template(interface)
        timers: list[int] = []
        for key, default in (("hello-interval", "10s"), ("dead-interval", "40s")):
            raw = row.get(key, default)
            parts = list(_DURATION.finditer(raw))
            if not parts or "".join(part[0] for part in parts) != raw:
                raise RuntimeError(f"Unrecognized OSPF timer {raw!r} on {self.node}")
            seconds = sum(int(part[1]) * _UNITS[part[2]] for part in parts)
            if seconds < 1 or int(seconds) != seconds:
                raise RuntimeError(f"OSPF timer is not whole seconds: {raw!r}")
            timers.append(int(seconds))
        return (timers[0], timers[1])

    def set_ospf_interface_timers(self, interface: str, hello: int, dead: int) -> None:
        template_id = self._ospf_single_interface_template(interface)["id"]
        self._cli(
            f"/routing ospf interface-template set {template_id} "
            f"hello-interval={int(hello)}s dead-interval={int(dead)}s"
        )

    def ospf_interface_neighbor_full(self, interface: str) -> bool:
        port = self._port(interface)

        def row_port(row: dict[str, str]) -> str:
            # RouterOS may append a VRF or address suffix, as in ``ether2%main``.
            return re.split(r"[%@,]", row.get("interface") or row.get("iface") or "")[0]

        return any(
            row.get("state", "").lower().startswith("full") and row_port(row) == port
            for row in self._rows("/routing/ospf/neighbor/print terse")
        )

    def block_ospf_transport(self) -> str:
        position = " place-before=0" if self._filter_rules() else ""
        rule_id = self._cli(
            ":put [/ip firewall filter add chain=input protocol=ospf action=drop"
            + position
            + "]"
        ).strip()
        if not re.fullmatch(r"\*[0-9A-Fa-f]+", rule_id):
            raise ValueError(f"RouterOS omitted the firewall rule ID: {rule_id!r}")
        return rule_id

    def ospf_transport_blocked(self) -> bool:
        return any(
            row.get("chain") == "input"
            and row.get("protocol") in {"ospf", "89"}
            and row.get("action") == "drop"
            and row.get("disabled", "no") == "no"
            for row in self._rows("/ip/firewall/filter/print terse where !disabled")
        )

    def unblock_ospf_transport(self, filter_id: str) -> None:
        if not re.fullmatch(r"\*[0-9A-Fa-f]+", filter_id):
            raise ValueError(f"Invalid RouterOS firewall rule ID: {filter_id!r}")
        self._cli(f"/ip firewall filter remove {filter_id}")
