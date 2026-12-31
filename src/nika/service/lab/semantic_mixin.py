"""Backend-neutral semantic lab operations shared by Kathara and Containerlab."""

from __future__ import annotations

import base64
import json
import re
import shlex
from typing import Literal

from nika.runtime.shared.execution import EXEC_TIMEOUT_MARKER
from nika.service.lab.addresses import (
    containerlab_data_eth0,
    is_management_ip,
    is_service_ipv4,
    management_networks,
)
from nika.service.lab.protocols import CommandExecutor
from nika.telemetry import MGMT_VRF
from nika.utils.parallel import bounded_parallel_map


def _loads_exec_json(output: str, *, command: str, node: str):
    """Parse JSON from ``exec_cmd``. A timeout sentinel is not a parse error."""
    if output.startswith(EXEC_TIMEOUT_MARKER):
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

SYSTEMCTL_TIMEOUT_SEC = 90
# dhcpd serves once its process holds the UDP port 67 socket (0043 in
# /proc/net/udp). Prints DHCPD_READY and exits 0, or exits 1 after 60 s.
DHCPD_READY = (
    "for _ in $(seq 120); do pgrep -x dhcpd >/dev/null && "
    "awk '$2 ~ /:0043$/ {f = 1} END {exit !f}' /proc/net/udp "
    "&& echo DHCPD_READY && exit 0; sleep 0.5; done; exit 1"
)
DHCPD_READY_TIMEOUT_SEC = 75


def _host_ip(
    api: CommandExecutor,
    node: str,
    *,
    with_prefix: bool,
    prefer_ifaces: tuple[str, ...],
    explicit_iface: str | None = None,
) -> str | None:
    """Select from one address snapshot, preserving interface and address order."""
    runtime = getattr(api, "_runtime", api)
    data_eth0 = containerlab_data_eth0(runtime)
    excluded = VM_MGMT_IFACES
    if data_eth0 is not None:
        excluded = excluded | {"mgmt0"}
        if node not in data_eth0:
            excluded = excluded | {"eth0"}
    output = api.exec_cmd(node, "ip -j addr")
    excluded_networks = management_networks(runtime)
    addresses: dict[str, str] = {}
    for link in _loads_exec_json(output, command="ip -j addr", node=node):
        if link.get("ifname") in excluded or link.get("master") == MGMT_VRF:
            continue
        for addr in link.get("addr_info", []):
            ip = addr.get("local")
            if (
                addr.get("family") != "inet"
                or not ip
                or not is_service_ipv4(ip, excluded_networks)
            ):
                continue
            prefix = addr.get("prefixlen")
            if with_prefix and prefix is not None:
                ip = f"{ip}/{prefix}"
            addresses.setdefault(link.get("ifname"), ip)
            break
    # Explicit requests on an unknown backend may name a management interface.
    if explicit_iface is not None and explicit_iface in addresses:
        return addresses[explicit_iface]
    known_backend = (
        data_eth0 is not None or getattr(runtime, "backend", None) == "kathara"
    )
    for iface in prefer_ifaces:
        ip = addresses.get(iface)
        if ip and (known_backend or not is_management_ip(ip)):
            return ip
    return next(
        (ip for ip in addresses.values() if known_backend or not is_management_ip(ip)),
        None,
    )


class SemanticOpsMixin(CommandExecutor):
    """Host, network, process, and service operations via ``exec_cmd``."""

    def get_interface_operstate(self, node: str, intf: str) -> str:
        quoted = shlex.quote(intf)
        output = self.exec_cmd(node, f"cat /sys/class/net/{quoted}/operstate")
        return output.strip().lower()

    def set_interface_state(
        self, node: str, intf: str, state: Literal["up", "down"]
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
        self,
        node: str,
        iface: str = "eth0",
        *,
        with_prefix: bool = False,
    ) -> str | None:
        return _host_ip(
            self, node, with_prefix=with_prefix, prefer_ifaces=(), explicit_iface=iface
        )

    def get_data_plane_host_ip(
        self,
        node: str,
        *,
        with_prefix: bool = False,
        prefer_ifaces: tuple[str, ...] = ("eth1", "eth0"),
    ) -> str | None:
        """Choose the first usable preferred interface, then fall back to link order.

        Skip management and telemetry addresses. Containerlab's eth0 is a
        management port unless the topology declares a data link on it.
        """
        return _host_ip(
            self, node, with_prefix=with_prefix, prefer_ifaces=prefer_ifaces
        )

    def get_default_gateway(self, node: str) -> str | None:
        output = self.exec_cmd(node, "ip -j route")
        routes = _loads_exec_json(output, command="ip -j route", node=node)
        for route in routes:
            if route.get("dst") == "default":
                gateway = route.get("gateway")
                if gateway:
                    return gateway
        return None

    def get_host_interfaces(
        self, node: str, *, include_loopback: bool = False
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

    def get_host_mac_address(self, node: str, iface: str = "eth0") -> str | None:
        quoted = shlex.quote(iface)
        result = self.exec_cmd(node, f"cat /sys/class/net/{quoted}/address").strip()
        return result or None

    def systemctl(
        self,
        node: str,
        service: str,
        operation: Literal["start", "stop", "restart"],
    ) -> str:
        # The image's systemctl replacement can take tens of seconds under a
        # small CPU quota, so allow it to finish before the next command.
        return self.exec_cmd(
            node, f"systemctl {operation} {service}", timeout=SYSTEMCTL_TIMEOUT_SEC
        )

    def kill_process(self, node: str, process_name: str) -> str:
        return self.exec_cmd(node, f"pkill -9 {process_name} 2>/dev/null; true")

    def write_file(self, node: str, path: str, content: str) -> str:
        encoded = base64.b64encode(content.encode()).decode()
        quoted_path = shlex.quote(path)
        return self.exec_cmd(node, f"echo {encoded} | base64 -d > {quoted_path}")

    def renew_dhcp_leases(self, nodes: list[str], intf: str = "eth0") -> None:
        quoted_intf = shlex.quote(intf)

        def renew(node: str) -> None:
            self.exec_cmd(node, f"dhclient -r {quoted_intf}")
            self.exec_cmd(node, f"dhclient -v {quoted_intf}")

        if not nodes:
            return
        # Clients are independent; renewing serially scales with client count.
        bounded_parallel_map(renew, nodes)

    def _restart_dhcpd(self, dhcp_server: str) -> None:
        """Restart isc-dhcp-server and wait until dhcpd serves again."""
        self.systemctl(dhcp_server, "isc-dhcp-server", "restart")
        out = self.exec_cmd(dhcp_server, DHCPD_READY, timeout=DHCPD_READY_TIMEOUT_SEC)
        if "DHCPD_READY" not in (out or ""):
            raise RuntimeError(
                f"dhcpd on {dhcp_server} is not serving after a restart."
            )

    @staticmethod
    def _subnet_escaped(subnet: str) -> str:
        return subnet.replace(".", "\\.")

    def dhcp_set_option_routers(
        self, dhcp_server: str, subnet: str, gateway: str
    ) -> None:
        sub = self._subnet_escaped(subnet)
        cmd = (
            f"sed -i '/subnet {sub} netmask 255\\.255\\.255\\.0/,/}}/ "
            f"s/option routers .*/option routers {gateway};/' /etc/dhcp/dhcpd.conf"
        )
        self.exec_cmd(dhcp_server, cmd)
        self._restart_dhcpd(dhcp_server)

    def dhcp_set_option_dns(self, dhcp_server: str, subnet: str, dns: str) -> None:
        sub = self._subnet_escaped(subnet)
        cmd = (
            f"sed -i '/subnet {sub} netmask 255\\.255\\.255\\.0/,/}}/ "
            f"s/option domain-name-servers .*/option domain-name-servers {dns};/' /etc/dhcp/dhcpd.conf"
        )
        self.exec_cmd(dhcp_server, cmd)
        self._restart_dhcpd(dhcp_server)

    def dhcp_delete_subnet(self, dhcp_server: str, subnet: str) -> None:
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
        self._restart_dhcpd(dhcp_server)
        self.exec_cmd(dhcp_server, "rm -f /var/lib/dhcp/dhcpd.leases~")

    def _process_state(self, node: str, process_name: str) -> bool | None:
        """Whether the process runs, or ``None`` when the answer is unreadable."""
        output = self.exec_cmd(
            node, f"pgrep -a {shlex.quote(process_name)} 2>/dev/null || echo NONE"
        )
        # A timeout message contains the command text, so accept only pgrep's
        # own lines instead of searching the output for the process name.
        lines = [line.split(maxsplit=1) for line in output.splitlines() if line.strip()]
        if not lines or any(not p[0].isdigit() and p != ["NONE"] for p in lines):
            return None
        return any(
            len(parts) == 2
            and process_name in parts[1]
            and not parts[1].endswith(" <defunct>")
            for parts in lines
        )

    def process_running(self, node: str, process_name: str) -> bool:
        return self._process_state(node, process_name) is True

    def process_not_running(self, node: str, process_name: str) -> bool:
        return self._process_state(node, process_name) is False

    def pidfile_running(self, node: str, pidfile: str) -> bool:
        quoted = shlex.quote(pidfile)
        output = self.exec_cmd(
            node,
            f"if [ -f {quoted} ] && kill -0 $(cat {quoted}) 2>/dev/null; then echo running; else echo not_running; fi",
        )
        return output.strip() == "running"

    def interface_exists(self, node: str, intf: str) -> bool:
        quoted = shlex.quote(intf)
        output = self.exec_cmd(node, f"ip link show {quoted} 2>&1")
        lowered = output.lower()
        return "does not exist" not in lowered and "no such device" not in lowered

    def iptables_rule_present(self, node: str, chain: str, rule_args: str) -> bool:
        check_cmd = f"iptables -C {chain} {rule_args} >/dev/null 2>&1 && echo present || echo absent"
        return self.exec_cmd(node, check_cmd).strip() == "present"

    def ping_ok(self, node: str, target: str, *, count: int = 1) -> bool:
        quoted = shlex.quote(target)
        output = self.exec_cmd(node, f"ping -c {count} -W 2 {quoted} 2>&1")
        return " 0% packet loss" in output or " 0% loss" in output

    def dig_query(
        self, node: str, domain: str, *, nameserver: str | None = None
    ) -> str:
        ns = f"@{shlex.quote(nameserver)} " if nameserver else ""
        quoted_domain = shlex.quote(domain)
        return self.exec_cmd(
            node, f"dig +short {ns}{quoted_domain} 2>/dev/null"
        ).strip()

    def file_contains(self, node: str, path: str, pattern: str) -> bool:
        quoted_path = shlex.quote(path)
        quoted_pat = shlex.quote(pattern)
        output = self.exec_cmd(
            node,
            f"grep -q -F {quoted_pat} {quoted_path} 2>/dev/null && echo yes || echo no",
        )
        return output.strip() == "yes"

    def start_background_od_traffic(
        self,
        od_dicts: dict[str, dict[str, int]],
        *,
        interval: int = 5,
        unit: str = "M",
        udp: bool = True,
        server_args: str = "",
        client_args: str = "",
        host_ips: dict[str, str] | None = None,
    ) -> list[str]:
        from nika.service.lab.od_flows import start_od_flows_background

        return start_od_flows_background(
            lambda node, cmd, *, timeout=10.0: self.exec_cmd(
                node, cmd, timeout=timeout
            ),
            od_dicts,
            resolve_ip=self.get_data_plane_host_ip,
            interval=interval,
            unit=unit,
            udp=udp,
            server_args=server_args,
            client_args=client_args,
            host_ips=host_ips,
        )
