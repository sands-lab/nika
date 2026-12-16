"""IOS XR (XRd) OSPF fault operations."""

from __future__ import annotations

import ipaddress
import re

from nika.failures.support.router_ops import OspfNeighbor
from nika.net_env.utils.iosxr.common import container_interface, iosxr_interface
from nika.net_env.utils.iosxr.fault_ops.base import (
    _FILTER_ACL,
    _ROUTE_PREFIX,
    IosxrFaultOpsBase,
)

_OSPF_FILTER_ACL = "CONTROL-FILTER"
_OSPF_FULL_NEIGHBOR = re.compile(r"^\S+\s+\d+\s+FULL/\S*\s.*?\s(\S+)\s*$", re.M)


class IosxrOspfMixin(IosxrFaultOpsBase):
    """OSPFv2 area, neighbor, timer, LSA, and transport filter ops for IOS XR."""

    def ospf_area_ranges(self, area: str) -> dict[str, bool]:
        current = None
        ranges = {}
        for line in self._show("show running-config router ospf").splitlines():
            if match := re.match(r"^ area (\S+)", line):
                token = match[1]
                current = str(
                    ipaddress.IPv4Address(int(token) if token.isdigit() else token)
                )
            elif current == area and (match := re.match(r"^  range (\S+)(.*)", line)):
                options = match[2].split()
                prefix = match[1] if "/" in match[1] else f"{match[1]}/{options[0]}"
                ranges[str(ipaddress.IPv4Network(prefix))] = "not-advertise" in options
        return ranges

    def set_ospf_area_ranges(
        self, area: str, prefixes: list[str], suppress: bool
    ) -> None:
        config = self._show("show running-config router ospf")
        processes = re.findall(r"^router ospf (\S+)$", config, re.M)
        if len(processes) != 1:
            raise ValueError(f"No single OSPF process on {self.node!r}")
        # XR requires edits to retain the configured decimal or dotted area spelling.
        areas = {
            str(ipaddress.IPv4Address(int(token) if token.isdigit() else token)): token
            for token in re.findall(r"^ area (\S+)$", config, re.M)
        }
        if area not in areas:
            raise ValueError(f"No OSPF area {area} on {self.node!r}")
        lines = []
        for prefix in prefixes:
            network = ipaddress.IPv4Network(prefix)
            value = str(network)
            lines.append(
                f"  range {value} not-advertise" if suppress else f"  no range {value}"
            )
        if lines:
            self._apply(
                f"router ospf {processes[0]}",
                f" area {areas[area]}",
                *lines,
                " !",
                "!",
            )

    def ospf_summary_lsa_ids(self, area: str) -> set[str]:
        output = self._show("show ospf database summary")
        current = None
        age = None
        result = set()
        for line in output.splitlines():
            if match := re.search(r"Summary Net Link States \(Area ([^)]+)\)", line):
                token = match[1]
                current = str(
                    ipaddress.IPv4Address(int(token) if token.isdigit() else token)
                )
            elif match := re.search(r"LS age:\s*(\d+)", line):
                age = int(match[1])
            elif current == area and age is not None and age < 3600:
                if match := re.search(r"Link State ID:\s*(\d+\.\d+\.\d+\.\d+)", line):
                    result.add(match[1])
        return result

    def ospf_neighbors(self) -> list[OspfNeighbor]:
        output = self._show("show ospf neighbor")
        return [
            OspfNeighbor(
                router_id,
                address,
                re.sub(r"^Gi(?=\d)", "GigabitEthernet", interface),
                state,
            )
            for router_id, state, address, interface in re.findall(
                r"^\s*(\d+\.\d+\.\d+\.\d+)\s+\d+\s+(\S+)\s+"
                r"(?:-\s+)?\S+\s+(\d+\.\d+\.\d+\.\d+)\s+(\S+)",
                output,
                re.M,
            )
        ]

    def ospf_bindings(self) -> dict[str, tuple[str, ...]]:
        bindings = {}
        process = area = None
        for line in self._show("show running-config router ospf").splitlines():
            if match := re.fullmatch(r"router ospf (\S+)", line):
                process, area = match[1], None
            elif match := re.fullmatch(r" area (\S+)", line):
                area = match[1]
            elif match := re.fullmatch(r"  interface (\S+)", line):
                if process and area:
                    interface = match[1]
                    bindings[f"{process}|{area}|{interface}"] = (interface,)
        return bindings

    def remove_ospf_binding(self, binding: str) -> None:
        process, area, interface = binding.split("|")
        self._apply(
            f"router ospf {process}",
            f" area {area}",
            f"  no interface {interface}",
            " !",
            "!",
        )

    def ospf_router_id(self) -> str | None:
        match = re.search(
            r'Routing Process "ospf [^"]+" with ID (\S+)', self._show("show ospf")
        )
        return match[1] if match else None

    def ospf_router_lsa_ids(self) -> set[str]:
        # Router-LSA rows begin with Link ID and Advertising Router.
        return set(
            re.findall(
                r"^\s*\d+\.\d+\.\d+\.\d+\s+(\d+\.\d+\.\d+\.\d+)\s+",
                self._show("show ospf database router"),
                re.M,
            )
        )

    def ospf_neighbor_ids(self) -> set[str]:
        return set(
            re.findall(
                r"^\s*(\d+\.\d+\.\d+\.\d+)\s+\d+\s+",
                self._show("show ospf neighbor"),
                re.M,
            )
        )

    def set_ospf_router_id(self, router_id: str) -> None:
        config = self._show("show running-config router ospf")
        processes = re.findall(r"^router ospf (\S+)$", config, re.M)
        if len(processes) != 1:
            raise ValueError(f"No single OSPF process on {self.node!r}")
        self._apply(
            f"router ospf {processes[0]}",
            f" router-id {ipaddress.IPv4Address(router_id)}",
            "!",
        )
        self._show(f"clear ospf {processes[0]} process")

    def ospf_routes(self) -> set[str]:
        return {
            m[2]
            for m in _ROUTE_PREFIX.finditer(self._show("show route ipv4 ospf"))
            if m[1] in {"O", "O IA", "O E1", "O E2"}
        }

    def connected_routes(self) -> set[str]:
        return {
            m[2]
            for m in _ROUTE_PREFIX.finditer(self._show("show route ipv4 connected"))
            if m[1] == "C"
        }

    def _ospf_area_of(self, xr_interface: str) -> tuple[str, str]:
        config = self._show("show running-config router ospf")
        process = "CORE"
        area = None
        for line in config.splitlines():
            if match := re.match(r"^router ospf (\S+)", line):
                process = match[1]
            elif match := re.match(r"^ area (\S+)\s*$", line):
                area = match[1]
            elif match := re.match(r"^  interface (\S+)\s*$", line):
                if match[1] == xr_interface and area is not None:
                    return process, area
        raise RuntimeError(f"No OSPF area binding for {xr_interface} on {self.node}")

    def ospf_network_type(self, interface: str) -> str:
        xr_if = self._xr_interface(interface)
        output = self._show(f"show ospf interface {xr_if}")
        match = re.search(r"Network Type (\S+)", output)
        if not match:
            raise RuntimeError(f"No OSPF network type for {xr_if} on {self.node}")
        token = match[1].strip(",").lower().replace("_", "-")
        if token in {"point-to-point", "pointtopoint"}:
            return "point-to-point"
        if token in {"non-broadcast", "nonbroadcast"}:
            return "non-broadcast"
        return "broadcast" if token == "broadcast" else token

    def ospf_interface_area_type(self, interface: str) -> tuple[str, str]:
        process, area = self._ospf_area_of(self._xr_interface(interface))
        config = self._show(f"show running-config router ospf {process} area {area}")
        match = re.search(r"^  (stub|nssa)\b", config, re.M)
        dotted = str(ipaddress.IPv4Address(int(area) if area.isdigit() else area))
        return dotted, match[1] if match else "normal"

    def set_ospf_interface_area_type(self, interface: str, area_type: str) -> None:
        if area_type not in {"normal", "stub"}:
            raise ValueError(f"Unsupported OSPF area type: {area_type}")
        process, area = self._ospf_area_of(self._xr_interface(interface))
        self._apply(
            f"router ospf {process}",
            f" area {area}",
            "  stub" if area_type == "stub" else "  no stub",
            " !",
            "!",
        )

    def ospf_interface_timers(self, interface: str) -> tuple[int, int]:
        xr_if = self._xr_interface(interface)
        output = self._show(f"show ospf interface {xr_if}")
        match = re.search(
            r"Timer intervals configured, Hello (\d+), Dead (\d+)", output
        )
        if not match:
            raise RuntimeError(f"No OSPF timers for {xr_if} on {self.node}")
        return int(match[1]), int(match[2])

    def set_ospf_interface_timers(self, interface: str, hello: int, dead: int) -> None:
        xr_if = self._xr_interface(interface)
        process, area = self._ospf_area_of(xr_if)
        self._apply(
            f"router ospf {process}",
            f" area {area}",
            f"  interface {xr_if}",
            f"   hello-interval {int(hello)}",
            f"   dead-interval {int(dead)}",
            "  !",
            " !",
            "!",
        )

    def ospf_interface_neighbor_full(self, interface: str) -> bool:
        xr_if = self._xr_interface(interface)
        detail = self._show(f"show ospf interface {xr_if}")
        match = re.search(r"Adjacent neighbor count is (\d+)", detail, re.I)
        if match:
            return int(match[1]) > 0
        return any(
            neighbor.interface == xr_if and neighbor.state.lower().startswith("full")
            for neighbor in self.ospf_neighbors()
        )

    def block_ospf(self) -> None:
        # XR applies an ingress interface ACL to traffic punted to the
        # router itself, so hellos from every neighbor stop arriving.
        lines = [
            f"ipv4 access-list {_FILTER_ACL}",
            " 10 deny ospf any any",
            " 20 permit ipv4 any any",
            "!",
        ]
        for interface, _address in self._addressed_interfaces():
            lines += [
                f"interface {interface}",
                f" ipv4 access-group {_FILTER_ACL} ingress",
                "!",
            ]
        self._apply(*lines)

    def ospf_blocked(self) -> bool:
        acl = self._show(f"show running-config ipv4 access-list {_FILTER_ACL}")
        ingress: dict[str, str] = {}
        interface = None
        for line in self._show("show running-config interface").splitlines():
            if match := re.fullmatch(r"interface (\S+)", line):
                interface = match[1]
            elif match := re.fullmatch(r" ipv4 access-group (\S+) ingress", line):
                if interface is not None:
                    ingress[interface] = match[1]
        return bool(re.search(r"\bdeny ospf any any\b", acl)) and all(
            ingress.get(name) == _FILTER_ACL
            for name, _address in self._addressed_interfaces()
        )

    def _ospf_config(self) -> tuple[str, dict[str, str]]:
        """Return the OSPF process and the area of each data interface."""
        config = self._show("show running-config router ospf")
        process = re.search(r"^router ospf (\S+)", config, re.M)
        if process is None:
            raise ValueError(f"No OSPF process on IOS XR router {self.node!r}")
        areas: dict[str, str] = {}
        area = None
        for line in config.splitlines():
            if match := re.fullmatch(r" area (\S+)", line):
                area = match[1]
            elif (match := re.fullmatch(r"  interface (\S+)", line)) and area:
                if container_interface(match[1]):
                    areas[match[1]] = area
        return process[1], areas

    def ospf_interface_areas(self) -> list[str]:
        return sorted(set(self._ospf_config()[1].values()))

    def renumber_ospf_area(self, area: str, new_area: str) -> None:
        process, areas = self._ospf_config()
        if area not in areas.values():
            raise ValueError(f"OSPF area {area!r} is absent on {self.node}")
        config = self._show("show running-config router ospf")
        block = re.search(
            rf"^ area {re.escape(area)}\n(.*?)(?=^ area |^!|\Z)", config, re.M | re.S
        )
        if block is None:
            raise ValueError(f"Cannot read OSPF area {area!r} on {self.node}")
        self._apply(
            f"router ospf {process}",
            f" no area {area}",
            f" area {new_area}",
            *block[1].splitlines(),
        )

    def ospf_interfaces(self) -> list[str]:
        return sorted(
            port
            for name in self._ospf_config()[1]
            if (port := container_interface(name))
        )

    def ospf_neighbor_interfaces(self) -> list[str]:
        return sorted(
            port
            for match in _OSPF_FULL_NEIGHBOR.finditer(self._show("show ospf neighbor"))
            if (port := container_interface(match[1]))
        )

    def remove_ospf_interface(self, interface: str) -> None:
        name = iosxr_interface(interface)
        process, areas = self._ospf_config()
        if name not in areas:
            raise ValueError(f"OSPF does not run on {self.node}:{interface}")
        self._apply(
            f"router ospf {process}",
            f" area {areas[name]}",
            f"  no interface {name}",
            " !",
            "!",
        )

    def _ospf_filter_interfaces(self) -> list[str]:
        addressed = {interface for interface, _ in self._addressed_interfaces()}
        return sorted(
            {
                interface
                for ports in self.ospf_bindings().values()
                for interface in ports
            }
            & addressed
        )

    def block_ospf_transport(self) -> str:
        interfaces = self._ospf_filter_interfaces()
        if not interfaces:
            raise ValueError(f"No OSPF interfaces on {self.node!r}")
        config = self._show("show running-config")
        if f"ipv4 access-list {_OSPF_FILTER_ACL}" in config:
            raise ValueError(f"ACL {_OSPF_FILTER_ACL} already exists on {self.node!r}")
        for interface, body in re.findall(
            r"^interface (\S+)\n(.*?)(?=^!|\Z)", config, re.M | re.S
        ):
            if interface in interfaces and re.search(
                r"^ ipv4 access-group \S+ ingress", body, re.M
            ):
                raise ValueError(f"{self.node}:{interface} already has an ingress ACL")
        lines = [
            f"ipv4 access-list {_OSPF_FILTER_ACL}",
            " 10 deny ospf any any",
            " 20 permit ipv4 any any",
            "!",
        ]
        for interface in interfaces:
            lines += [
                f"interface {interface}",
                f" ipv4 access-group {_OSPF_FILTER_ACL} ingress",
                "!",
            ]
        self._apply(*lines)
        return _OSPF_FILTER_ACL

    def ospf_transport_blocked(self) -> bool:
        acl = self._show(f"show running-config ipv4 access-list {_OSPF_FILTER_ACL}")
        if not re.search(r"^ 10 deny (?:ospf|89) any any\s*$", acl, re.M):
            return False
        config = self._show("show running-config interface")
        applied = {
            interface
            for interface, body in re.findall(
                r"^interface (\S+)\n(.*?)(?=^!|\Z)", config, re.M | re.S
            )
            if f" ipv4 access-group {_OSPF_FILTER_ACL} ingress" in body
        }
        interfaces = set(self._ospf_filter_interfaces())
        return bool(interfaces) and interfaces <= applied

    def unblock_ospf_transport(self, filter_id: str) -> None:
        if filter_id != _OSPF_FILTER_ACL:
            raise ValueError(f"Unknown IOS XR OSPF filter: {filter_id!r}")
        lines = []
        for interface in self._ospf_filter_interfaces():
            lines += [
                f"interface {interface}",
                f" no ipv4 access-group {_OSPF_FILTER_ACL} ingress",
                "!",
            ]
        self._apply(*lines)
        self._apply(f"no ipv4 access-list {_OSPF_FILTER_ACL}")
