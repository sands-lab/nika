"""Backend-neutral semantic lab operations shared by Kathara and Containerlab."""

from __future__ import annotations

import base64
import functools
import ipaddress
import json
import re
import shlex
from typing import Literal

from nika.service.lab.protocols import SupportsExec
from nika.telemetry import MGMT_VRF
from nika.utils.parallel import bounded_parallel_map

_TIMEOUT_SENTINEL = "[TIMEOUT]"


def _loads_exec_json(output: str, *, command: str, node: str):
    """Parse JSON from ``exec_cmd``. A timeout sentinel is not a parse error."""
    if output.startswith(_TIMEOUT_SENTINEL):
        raise RuntimeError(f"Timed out running `{command}` on {node}: {output.strip()}")
    try:
        return json.loads(output)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Failed to parse `{command}` output on {node}: {exc}"
        ) from exc


# vrnetlab router images (RouterOS) bridge the VM's management port inside the
# container. Its address is the same on every router and unreachable from the
# lab, so it never stands for the node.
VM_MGMT_IFACES = frozenset({"br-mgmt"})

# Containerlab management bridge ranges used by NIKA labs.
_CLAB_MGMT_PREFIXES = ("172.100.", "172.101.", "172.20.", "172.18.")


@functools.cache
def _docker_bridge_networks() -> tuple[ipaddress.IPv4Network, ...]:
    """Subnets of Docker's default bridge, which Kathara ``bridged`` nodes join."""
    try:
        import docker

        ipam = docker.from_env().networks.get("bridge").attrs["IPAM"]["Config"]
        return tuple(
            ipaddress.IPv4Network(entry["Subnet"])
            for entry in ipam
            if "." in entry.get("Subnet", "")
        )
    except Exception:  # noqa: BLE001 - Docker default when the daemon is unreachable
        return (ipaddress.IPv4Network("172.17.0.0/16"),)


def _is_management_ip(ip: str) -> bool:
    bare = ip.split("/", 1)[0]
    if bare.startswith(_CLAB_MGMT_PREFIXES):
        return True
    address = ipaddress.IPv4Address(bare)
    return any(address in network for network in _docker_bridge_networks())


def _ipv4_by_iface(
    output: str,
    *,
    node: str,
    with_prefix: bool,
    excluded_interfaces: frozenset[str] | set[str] = frozenset(),
    excluded_networks: tuple = (),
) -> dict[str, str]:
    """Map each interface to its first non-loopback IPv4 address, in link order."""
    from nika.problems.support.oracle import is_service_ipv4

    addresses: dict[str, str] = {}
    for link in _loads_exec_json(output, command="ip -j addr", node=node):
        if (
            link.get("ifname") in VM_MGMT_IFACES | excluded_interfaces
            or link.get("master") == MGMT_VRF
        ):
            continue
        for addr in link.get("addr_info", []):
            ip = addr.get("local")
            if (
                addr.get("family") != "inet"
                or not ip
                or not is_service_ipv4(ip)
                or any(
                    ipaddress.ip_address(ip) in network for network in excluded_networks
                )
            ):
                continue
            prefix = addr.get("prefixlen")
            if with_prefix and prefix is not None:
                ip = f"{ip}/{prefix}"
            addresses.setdefault(link.get("ifname"), ip)
            break
    return addresses


class SemanticOpsMixin:
    """Host, network, process, and service operations via ``exec_cmd``."""

    def get_interface_operstate(self: SupportsExec, node: str, intf: str) -> str:
        quoted = shlex.quote(intf)
        output = self.exec_cmd(node, f"cat /sys/class/net/{quoted}/operstate")
        return output.strip().lower()

    def set_interface_state(
        self: SupportsExec, node: str, intf: str, state: Literal["up", "down"]
    ) -> str:
        quoted = shlex.quote(intf)
        result = self.exec_cmd(node, f"ip link set {quoted} {state}")
        from nika.utils.network_change_log import log_network_change

        log_network_change(
            f"link {state} on {node}:{intf}",
            mechanism="link_operstate",
            host=node,
            intf=intf,
            action=state,
        )
        return result

    def get_host_ip(
        self: SupportsExec,
        node: str,
        iface: str = "eth0",
        *,
        with_prefix: bool = False,
    ) -> str | None:
        from nika.problems.support.oracle import (
            containerlab_data_eth0,
            management_interfaces,
            management_networks,
        )

        runtime = getattr(self, "_runtime", self)
        data_eth0 = containerlab_data_eth0(runtime)
        excluded = management_interfaces(data_eth0, node)
        addresses = _ipv4_by_iface(
            self.exec_cmd(node, "ip -j addr"),
            node=node,
            with_prefix=with_prefix,
            excluded_interfaces=excluded,
            excluded_networks=management_networks(runtime),
        )
        return addresses.get(iface) or next(
            (
                ip
                for ip in addresses.values()
                if data_eth0 is not None
                or getattr(runtime, "backend", None) == "kathara"
                or not _is_management_ip(ip)
            ),
            None,
        )

    def get_data_plane_host_ip(
        self: SupportsExec,
        node: str,
        *,
        with_prefix: bool = False,
        prefer_ifaces: tuple[str, ...] = ("eth1", "eth0"),
    ) -> str | None:
        """Prefer data-plane ifaces (eth1 on Containerlab linux) over mgmt eth0.

        Only an address on the named interface counts, so interfaces created
        inside the node (for example a k3s ``flannel.1``) never stand in for a
        missing ``eth1``. Management addresses (Containerlab management
        bridges, Docker's default bridge on Kathara ``bridged`` nodes) are
        excluded. Without any preferred interface, return a data-plane address.
        """
        from nika.problems.support.oracle import (
            containerlab_data_eth0,
            management_interfaces,
            management_networks,
        )

        runtime = getattr(self, "_runtime", self)
        data_eth0 = containerlab_data_eth0(runtime)
        excluded = management_interfaces(data_eth0, node)
        addresses = _ipv4_by_iface(
            self.exec_cmd(node, "ip -j addr"),
            node=node,
            with_prefix=with_prefix,
            excluded_interfaces=excluded,
            excluded_networks=management_networks(runtime),
        )
        for iface in prefer_ifaces:
            ip = addresses.get(iface)
            if ip and (
                data_eth0 is not None
                or getattr(runtime, "backend", None) == "kathara"
                or not _is_management_ip(ip)
            ):
                return ip
        return next(
            (
                ip
                for ip in addresses.values()
                if data_eth0 is not None
                or getattr(runtime, "backend", None) == "kathara"
                or not _is_management_ip(ip)
            ),
            None,
        )

    def get_default_gateway(self: SupportsExec, node: str) -> str | None:
        output = self.exec_cmd(node, "ip -j route")
        routes = _loads_exec_json(output, command="ip -j route", node=node)
        for route in routes:
            if route.get("dst") == "default":
                gateway = route.get("gateway")
                if gateway:
                    return gateway
        return None

    def get_host_interfaces(
        self: SupportsExec, node: str, *, include_loopback: bool = False
    ) -> list[str]:
        output = self.exec_cmd(node, "ip -j addr")
        ifaces = _loads_exec_json(output, command="ip -j addr", node=node)
        names: list[str] = []
        for link in ifaces:
            name = link.get("ifname")
            if not name:
                continue
            if not include_loopback and name == "lo":
                continue
            if "br" in name:
                continue
            names.append(name)
        return names

    def get_host_mac_address(
        self: SupportsExec, node: str, iface: str = "eth0"
    ) -> str | None:
        quoted = shlex.quote(iface)
        result = self.exec_cmd(node, f"cat /sys/class/net/{quoted}/address").strip()
        return result or None

    def systemctl(
        self: SupportsExec,
        node: str,
        service: str,
        operation: Literal["start", "stop", "restart"],
    ) -> str:
        return self.exec_cmd(node, f"systemctl {operation} {service}")

    def kill_process(self: SupportsExec, node: str, process_name: str) -> str:
        return self.exec_cmd(node, f"pkill -9 {process_name} 2>/dev/null; true")

    def write_file(self: SupportsExec, node: str, path: str, content: str) -> str:
        encoded = base64.b64encode(content.encode()).decode()
        quoted_path = shlex.quote(path)
        return self.exec_cmd(node, f"echo {encoded} | base64 -d > {quoted_path}")

    def renew_dhcp_leases(
        self: SupportsExec, nodes: list[str], intf: str = "eth0"
    ) -> None:
        quoted_intf = shlex.quote(intf)

        def renew(node: str) -> None:
            self.exec_cmd(node, f"dhclient -r {quoted_intf}")
            self.exec_cmd(node, f"dhclient -v {quoted_intf}")

        if not nodes:
            return
        # Clients are independent; renewing serially scales with client count.
        bounded_parallel_map(renew, nodes)

    @staticmethod
    def _subnet_escaped(subnet: str) -> str:
        return subnet.replace(".", "\\.")

    def dhcp_set_option_routers(
        self: SupportsExec, dhcp_server: str, subnet: str, gateway: str
    ) -> None:
        sub = self._subnet_escaped(subnet)
        cmd = (
            f"sed -i '/subnet {sub} netmask 255\\.255\\.255\\.0/,/}}/ "
            f"s/option routers .*/option routers {gateway};/' /etc/dhcp/dhcpd.conf"
        )
        self.exec_cmd(dhcp_server, cmd)
        self.systemctl(dhcp_server, "isc-dhcp-server", "restart")

    def dhcp_set_option_dns(
        self: SupportsExec, dhcp_server: str, subnet: str, dns: str
    ) -> None:
        sub = self._subnet_escaped(subnet)
        cmd = (
            f"sed -i '/subnet {sub} netmask 255\\.255\\.255\\.0/,/}}/ "
            f"s/option domain-name-servers .*/option domain-name-servers {dns};/' /etc/dhcp/dhcpd.conf"
        )
        self.exec_cmd(dhcp_server, cmd)
        self.systemctl(dhcp_server, "isc-dhcp-server", "restart")

    def dhcp_delete_subnet(self: SupportsExec, dhcp_server: str, subnet: str) -> None:
        # Edit host-side and write the result back: no helper script or
        # backup file is left on the node for agents to find.
        path = "/etc/dhcp/dhcpd.conf"
        text = self.exec_cmd(dhcp_server, f"cat {path}")
        pattern = re.compile(rf"^\s*subnet\s+{re.escape(subnet)}\s+netmask\s", re.M)
        if not pattern.search(text or ""):
            raise RuntimeError(
                f"subnet block not found for {subnet!r} on {dhcp_server}"
            )
        out: list[str] = []
        skip = False
        depth = 0
        for line in text.splitlines(True):
            if not skip and pattern.match(line):
                skip = True
                depth = line.count("{") - line.count("}")
                continue
            if skip:
                depth += line.count("{") - line.count("}")
                if depth <= 0:
                    skip = False
                continue
            out.append(line)
        self.write_file(dhcp_server, path, "".join(out))
        self.systemctl(dhcp_server, "isc-dhcp-server", "restart")
        self.exec_cmd(dhcp_server, "rm -f /var/lib/dhcp/dhcpd.leases~")
        self.exec_cmd(
            dhcp_server,
            "for i in 1 2 3 4 5; do "
            "systemctl is-active --quiet isc-dhcp-server && break; sleep 1; done",
        )

    def process_running(self: SupportsExec, node: str, process_name: str) -> bool:
        quoted = shlex.quote(process_name)
        output = self.exec_cmd(
            node, f"pgrep -a {quoted} 2>/dev/null || echo NONE"
        ).strip()
        # Some runtimes return a timeout message containing the command text.
        # Require a pgrep PID line rather than matching the process name in
        # that diagnostic string.
        return any(
            (parts := line.split(maxsplit=1))[0].isdigit()
            and len(parts) == 2
            and process_name in parts[1]
            and not parts[1].endswith(" <defunct>")
            for line in output.splitlines()
            if line.split()
        )

    def process_not_running(self: SupportsExec, node: str, process_name: str) -> bool:
        return not self.process_running(node, process_name)

    def pidfile_running(self: SupportsExec, node: str, pidfile: str) -> bool:
        quoted = shlex.quote(pidfile)
        output = self.exec_cmd(
            node,
            f"if [ -f {quoted} ] && kill -0 $(cat {quoted}) 2>/dev/null; then echo running; else echo not_running; fi",
        )
        return output.strip() == "running"

    def interface_exists(self: SupportsExec, node: str, intf: str) -> bool:
        quoted = shlex.quote(intf)
        output = self.exec_cmd(node, f"ip link show {quoted} 2>&1")
        lowered = output.lower()
        return "does not exist" not in lowered and "no such device" not in lowered

    def iptables_rule_present(
        self: SupportsExec, node: str, chain: str, rule_args: str
    ) -> bool:
        check_cmd = f"iptables -C {chain} {rule_args} >/dev/null 2>&1 && echo present || echo absent"
        return self.exec_cmd(node, check_cmd).strip() == "present"

    def ping_ok(self: SupportsExec, node: str, target: str, *, count: int = 1) -> bool:
        quoted = shlex.quote(target)
        output = self.exec_cmd(node, f"ping -c {count} -W 2 {quoted} 2>&1")
        return " 0% packet loss" in output or " 0% loss" in output

    def dig_query(
        self: SupportsExec, node: str, domain: str, *, nameserver: str | None = None
    ) -> str:
        ns = f"@{shlex.quote(nameserver)} " if nameserver else ""
        quoted_domain = shlex.quote(domain)
        return self.exec_cmd(
            node, f"dig +short {ns}{quoted_domain} 2>/dev/null"
        ).strip()

    def file_contains(self: SupportsExec, node: str, path: str, pattern: str) -> bool:
        quoted_path = shlex.quote(path)
        quoted_pat = shlex.quote(pattern)
        output = self.exec_cmd(
            node,
            f"grep -q -F {quoted_pat} {quoted_path} 2>/dev/null && echo yes || echo no",
        )
        return output.strip() == "yes"

    def start_background_od_traffic(
        self: SupportsExec,
        od_dicts: dict[str, dict[str, int]],
        *,
        interval: int = 5,
        unit: str = "M",
        udp: bool = True,
        server_args: str = "",
        client_args: str = "",
        host_ips: dict[str, str] | None = None,
    ) -> list[str]:
        from nika.traffic.od_flows import start_od_flows_background

        return start_od_flows_background(
            self.exec_cmd,
            od_dicts,
            resolve_ip=self.get_data_plane_host_ip,
            interval=interval,
            unit=unit,
            udp=udp,
            server_args=server_args,
            client_args=client_args,
            host_ips=host_ips,
        )
