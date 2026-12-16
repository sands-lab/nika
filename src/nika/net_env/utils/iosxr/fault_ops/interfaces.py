"""IOS XR (XRd) interface, static route, and ICMP filter fault operations."""

from __future__ import annotations

import ipaddress
import re

from nika.net_env.utils.iosxr.common import iosxr_interface
from nika.net_env.utils.iosxr.fault_ops.base import IosxrFaultOpsBase

FRAG_FILTER_ACL = "EDGE-FILTER"
_STATIC_NULL0 = re.compile(r"^\s+(\d+\.\d+\.\d+\.\d+/\d+)\s+Null0\s*$", re.MULTILINE)


class IosxrInterfacesMixin(IosxrFaultOpsBase):
    """Interface, MTU, ICMP frag-needed ACL, and static blackhole ops for IOS XR."""

    def interface_mtu(self, interface: str) -> int | None:
        output = self._show(f"show ipv4 interface {iosxr_interface(interface)}")
        match = re.search(r"\((\d+) is available to IP\)", output)
        return int(match[1]) if match else None

    def interface_addresses(self, interface: str) -> list[str]:
        output = self._show(f"show ipv4 interface {iosxr_interface(interface)}")
        return re.findall(r"Internet address is (\d+\.\d+\.\d+\.\d+/\d+)", output)

    def set_interface_mtu(self, interface: str, mtu: int) -> None:
        self._apply(
            f"interface {iosxr_interface(interface)}", f" ipv4 mtu {int(mtu)}", "!"
        )

    def block_icmp_frag_needed(self) -> None:
        interfaces = {name for name, _ in self._addressed_interfaces()}
        if not interfaces:
            raise ValueError(f"No addressed interfaces on {self.node!r}")
        config = self.save_config()
        if f"ipv4 access-list {FRAG_FILTER_ACL}" in config:
            raise ValueError(f"ACL {FRAG_FILTER_ACL} already exists on {self.node!r}")
        for name, body in re.findall(
            r"^interface (\S+)\n(.*?)(?=^!|\Z)", config, re.M | re.S
        ):
            if name in interfaces and re.search(r"^ ipv4 access-group ", body, re.M):
                raise ValueError(f"{self.node}:{name} already has an IPv4 ACL")
        lines = [
            f"ipv4 access-list {FRAG_FILTER_ACL}",
            " 10 deny icmp any any packet-too-big",
            " 20 permit ipv4 any any",
            "!",
        ]
        for name in sorted(interfaces):
            lines += [
                f"interface {name}",
                f" ipv4 access-group {FRAG_FILTER_ACL} ingress",
                f" ipv4 access-group {FRAG_FILTER_ACL} egress",
                "!",
            ]
        self._apply(*lines)

    def icmp_frag_needed_blocked(self) -> bool:
        acl = self._show(f"show running-config ipv4 access-list {FRAG_FILTER_ACL}")
        if not re.search(r"^ 10 deny icmp any any packet-too-big\s*$", acl, re.M):
            return False
        config = self._show("show running-config interface")
        applied = {
            name
            for name, body in re.findall(
                r"^interface (\S+)\n(.*?)(?=^!|\Z)", config, re.M | re.S
            )
            if all(
                f" ipv4 access-group {FRAG_FILTER_ACL} {direction}" in body
                for direction in ("ingress", "egress")
            )
        }
        interfaces = {name for name, _ in self._addressed_interfaces()}
        return bool(interfaces) and interfaces <= applied

    def interface_up(self, interface: str) -> bool:
        output = self._show(f"show interfaces {iosxr_interface(interface)} brief")
        return bool(re.search(r"^\s*\S+\s+up\s+up\b", output, re.M | re.I))

    def reattach_interface(self, interface: str) -> None:
        # XRd's software packet path keeps the socket of the Linux interface it
        # found at boot; a restart binds the returned interface again without
        # interrupting the other ports.
        self._show("process restart spp")

    def ipv4_addresses(self) -> set[str]:
        return set(
            re.findall(
                r"^\S+\s+(\d+\.\d+\.\d+\.\d+)\s",
                self._show("show ipv4 interface brief"),
                re.M,
            )
        )

    def add_blackhole_route(self, prefix: str) -> None:
        self._apply(
            "router static",
            " address-family ipv4 unicast",
            f"  {ipaddress.ip_network(prefix, strict=False)} Null0",
            " !",
            "!",
        )

    def blackhole_routes(self) -> list[str]:
        return sorted(
            set(_STATIC_NULL0.findall(self._show("show running-config router static")))
        )
