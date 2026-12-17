import asyncio
import json
import re
import shlex
import time
from typing import Literal

from func_timeout import func_timeout
from func_timeout.exceptions import FunctionTimedOut
from Kathara.exceptions import MachineNotFoundError
from Kathara.foundation.manager.stats.ILinkStats import ILinkStats
from Kathara.manager.Kathara import Kathara

import nika.runtime.kathara.patch  # noqa: F401  # agent shell output and exec errors
from nika.runtime.kathara.docker_utils import link_neighbors
from nika.runtime.shared.containers import isolated_container_pid
from nika.runtime.shared.execution import EXEC_TIMEOUT_MARKER, merge_exec_output
from nika.runtime.shared.shell import (
    ShellResolver,
    curl_web_test_command,
    iperf_arguments,
    iperf_server_commands,
    ping_exec_timeout,
    validate_curl_times,
    validate_iperf_duration,
)
from nika.runtime.spec import MachineInventory, NodeRole
from nika.service.lab.reachability import PingReachabilityMixin
from nika.service.lab.semantic_mixin import VM_MGMT_IFACES, SemanticOpsMixin
from nika.service.lab.tc_api import TCMixin

# systemctl start/stop/restart return once the job is queued or done; poll
# the unit state for up to this long instead of sleeping a fixed 5 s.
_SERVICE_SETTLE_SEC = 5.0
_SERVICE_POLL_SEC = 0.5


class KatharaBaseAPI(TCMixin, SemanticOpsMixin, PingReachabilityMixin):
    """
    Base interfaces to interact with the Kathara.
    """

    def __init__(self, lab_name: str, *, session_meta: dict | None = None):
        self.instance = Kathara.get_instance()
        if session_meta is None:
            from nika.utils.session_store import SessionStore

            store = SessionStore()
            matches = [
                row
                for row in store.list_running_sessions()
                if row.get("lab_name") == lab_name
            ]
            if len(matches) == 1:
                session_meta = store.get_session(str(matches[0]["session_id"]))
        lab = self.instance.get_lab_from_api(lab_name=lab_name)
        if lab is None:
            raise ValueError(f"Lab {lab_name} not found.")
        self.lab = lab
        self._shell = ShellResolver()
        raw_identities = ((session_meta or {}).get("metadata") or {}).get(
            "machine_identities"
        )
        self.machine_inventory = (
            MachineInventory.from_dict(raw_identities)
            if isinstance(raw_identities, dict)
            else None
        )

    def _require_machine_inventory(self) -> MachineInventory:
        if self.machine_inventory is None:
            raise ValueError(
                "Kathara machine identities are unavailable; construct the API "
                "with session metadata."
            )
        self.machine_inventory.validate(set(self.lab.machines))
        return self.machine_inventory

    def resolve_role_node(
        self,
        *,
        role: NodeRole | None = None,
        capability: str | None = None,
        default: str,
    ) -> str:
        """Resolve a node by declared role/capability, falling back to ``default``."""
        inventory = getattr(self, "machine_inventory", None)
        if inventory is not None:
            return inventory.resolve_node(
                role=role, capability=capability, fallback=default
            )
        return default

    def _get_lab_link_stats(self) -> dict[str, ILinkStats]:
        """Get the link stats of the lab."""
        return next(self.instance.get_links_stats(lab_name=self.lab.name))

    def _preferred_shell(self, host_name: str) -> str | None:
        machine = self.lab.machines.get(host_name)
        if machine is not None and "shell" in machine.meta:
            return machine.get_shell()
        return None

    # Sentinel returned to AGENT-FACING callers on exec timeout (the agent can
    # reason about it). Internal orchestration code must never treat it as
    # data — use exec_cmd_checked instead.

    def exec_cmd(self, host_name: str, command: str, timeout: float = 10) -> str:
        """
        Run a command on a machine and return its output as a string.
        """
        cmd_timeout = timeout

        def _run() -> str:
            # The first call per node probes its shell; keep that probe under
            # the same timeout as the command.
            return self._shell.exec_via_shell(
                host_name,
                command,
                lambda node, cmd, timeout=cmd_timeout: self._run_cmd(node, cmd),
                preferred_shell=self._preferred_shell(host_name),
                timeout=cmd_timeout,
            )

        try:
            output = func_timeout(cmd_timeout, _run)
            if not isinstance(output, str):
                raise RuntimeError(f"Missing command output from {host_name}")
            return output
        except FunctionTimedOut:
            return f"{EXEC_TIMEOUT_MARKER} Command '{command}' on '{host_name}' exceeded {cmd_timeout}s."

    def exec_cmd_checked(
        self,
        host_name: str,
        command: str,
        timeout: float = 10,
        retries: int = 2,
        retry_delay: float = 5.0,
    ) -> str:
        """exec_cmd for ORCHESTRATION callers: retries transient timeouts and
        raises instead of returning the ``[TIMEOUT]`` sentinel as data.

        Right after a (re)deploy a container can be slow for a few seconds;
        without this, the sentinel string leaks into JSON parsers and
        verification comparisons and produces misleading downstream errors.
        """
        last_output = ""
        for attempt in range(retries + 1):
            output = self.exec_cmd(host_name, command, timeout=timeout)
            if not output.startswith(EXEC_TIMEOUT_MARKER):
                return output
            last_output = output
            if attempt < retries:
                time.sleep(retry_delay)
        raise RuntimeError(
            f"Command on '{host_name}' kept timing out after {retries + 1} "
            f"attempts ({timeout}s each): {last_output}"
        )

    def get_host_net_config(self, host_name: str) -> dict:
        """
        Get the network configuration of a host, including ifconfig, ip addr, and ip route.
        """
        config = {}
        config["host_name"] = host_name
        config["ifconfig"] = self.exec_cmd(host_name, "ifconfig -a")
        config["ip_addr"] = self.exec_cmd(host_name, "ip addr")
        config["ip_route"] = self.exec_cmd(host_name, "ip route")
        return config

    def get_connected_devices(self, host_name: str) -> list[str]:
        """
        Get the list of devices connected to a host.
        """
        links = self._get_lab_link_stats()
        return link_neighbors(links.values(), host_name)

    def get_host_ip(
        self, node: str, iface: str = "eth0", *, with_prefix: bool = False
    ) -> str | None:
        """
        Get the IPv4 address of a host via `ip -j addr`.
        Prefer the given interface (default: eth0).

        :param node:      target host
        :param iface:     interface name, default "eth0"
        :param with_prefix: if True, return "ip/prefix" (e.g. 192.168.1.10/24)
                            if False, return only "ip" (e.g. 192.168.1.10)
        """

        cmd = "ip -j addr"
        # checked: a slow container right after deploy must retry, not hand a
        # "[TIMEOUT] ..." string to json.loads below.
        # A successful address read is JSON even when no address is assigned.
        # Retry one empty exec response before treating it as a parsing failure.
        output = ""
        for _ in range(2):
            result = self.exec_cmd_checked(node, cmd)
            output = "\n".join(result) if isinstance(result, list) else result
            if output.strip():
                break

        try:
            ifaces = json.loads(output)
        except json.JSONDecodeError as e:
            raise RuntimeError(
                f"Failed to parse `ip -j addr` output from '{node}': {e}; "
                f"raw output started with: {output[:200]!r}"
            ) from e

        def format_ip(ip: str, prefix: int | None) -> str:
            if with_prefix and prefix is not None:
                return f"{ip}/{prefix}"
            return ip

        for link in ifaces:
            if link.get("ifname") != iface:
                continue

            for addr in link.get("addr_info", []):
                if addr.get("family") != "inet":
                    continue
                ip = addr.get("local")
                prefix = addr.get("prefixlen")
                if ip and not ip.startswith("127."):
                    return format_ip(ip, prefix)

        for link in ifaces:
            if link.get("ifname") in VM_MGMT_IFACES:
                continue
            for addr in link.get("addr_info", []):
                if addr.get("family") != "inet":
                    continue
                ip = addr.get("local")
                prefix = addr.get("prefixlen")
                if ip and not ip.startswith("127."):
                    return format_ip(ip, prefix)

        return None

    async def exec_cmd_async(
        self, host_name: str, command: str, timeout: float = 10
    ) -> str:
        """
        Run a command on a machine asynchronously and return its output as a string.
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, lambda: self.exec_cmd(host_name, command, timeout=timeout)
        )

    def _run_cmd(self, host_name: str, command: str) -> str:
        """
        Run a command on a machine and return its output as a string,
        decoding bytes and filtering out None/empty/zeros.

        Agent-facing length limits are enforced by the MCP gateway
        (``nika.mcp.tool_output_*``), not here.
        """
        try:
            isolated_container_pid(
                self.instance.get_machine_api_object(
                    machine_name=host_name, lab_name=self.lab.name
                )
            )
            result = self.instance.exec(
                machine_name=host_name,
                command=command,
                lab_name=self.lab.name,
                stream=False,
            )
            if not isinstance(result, tuple):
                raise RuntimeError(
                    "Kathara returned a stream for a non-streaming command"
                )
            stdout, stderr, _ = result
            return merge_exec_output(stdout, stderr)

        except MachineNotFoundError:
            return f"Machine {host_name} not found in lab {self.lab.name}."

        except Exception as e:  # noqa: BLE001 - return exec error string to caller
            return f"Error executing command on {host_name}: {e}"

    async def get_reachability(self) -> str:
        return await self._get_reachability_async()

    def load_machines(self) -> None:
        self._load_inventory(self._require_machine_inventory())

    def _load_inventory(self, inventory: MachineInventory) -> None:
        self.bmv2_switches = inventory.names_for_capability("bmv2")
        self.ovs_switches = inventory.names_for_capability("ovs")
        self.sdn_controllers = inventory.names_for_role(NodeRole.CONTROLLER)
        self.hosts = inventory.names_for_role(NodeRole.HOST)
        self.routers = inventory.names_for_role(NodeRole.ROUTER)
        self.switches = inventory.names_for_role(NodeRole.SWITCH)
        self.servers = inventory.services()

    async def _get_reachability_async(self) -> str:
        inventory = self._require_machine_inventory()
        self._load_inventory(inventory)
        host_names = inventory.reachability_targets()
        host_ips = {host_name: self.get_host_ip(host_name) for host_name in host_names}
        return await self._sampled_reachability(host_ips)

    def ping_pair(
        self, host_a: str, host_b: str, count: int = 4, args: str = ""
    ) -> str:
        """
        Ping from one host to another in the lab.
        """
        ip_re = r"\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b"
        if not re.match(ip_re, host_b):
            host_b_ip = self.get_host_ip(host_b)
            if host_b_ip is None:
                return f"Cannot get IP address of host {host_b}."
            host_b = host_b_ip

        command = f"ping -c {count} {host_b} {args}"
        # Unanswered pings linger ~10s after the last probe; budget for it so a
        # black-holed path reports 100% loss instead of a timeout.
        return self.exec_cmd(host_a, command, timeout=ping_exec_timeout(count))

    def traceroute(self, host_name: str, dst_ip: str) -> str:
        """
        Run a traceroute from a host to a destination IP.
        """
        command = f"traceroute {dst_ip}"
        return self.exec_cmd(host_name, command)

    def iperf_test(
        self,
        client_host_name: str,
        server_host_name: str,
        duration: int = 10,
        client_args: str = "",
        server_args: str = "",
    ) -> str:
        """
        Run an iperf test between two hosts.
        """
        duration = validate_iperf_duration(duration)
        start, stop = iperf_server_commands(server_args)
        quoted_client_args = iperf_arguments(client_args, role="client")
        server_ip = self.get_host_ip(server_host_name)
        if not server_ip:
            return f"Cannot get IP address of host {server_host_name}."
        client = f"iperf3 -c {shlex.quote(server_ip)} -t {duration} {quoted_client_args}".rstrip()
        try:
            self.exec_cmd(server_host_name, start)
            return self.exec_cmd(client_host_name, client, timeout=duration + 15)
        finally:
            # Stop only this server; scenario background iperf3 keeps running.
            self.exec_cmd(server_host_name, stop)

    def systemctl_ops(
        self,
        host_name: str,
        service_name: str,
        operation: Literal["start", "stop", "restart", "status"],
    ) -> str:
        """
        Perform systemctl operations (start, stop, restart, status) on a host.
        """
        result = self.exec_cmd(host_name, f"systemctl {operation} {service_name}")
        if operation != "status":
            self._wait_service_state(host_name, service_name, operation)
        return result

    def _wait_service_state(
        self, host_name: str, service_name: str, operation: str
    ) -> None:
        """Poll the unit until the operation took effect, up to 5 s."""
        want_active = operation != "stop"
        probe = f"systemctl is-active {shlex.quote(service_name)}"
        deadline = time.monotonic() + _SERVICE_SETTLE_SEC
        while True:
            state = self.exec_cmd(host_name, probe, timeout=5).strip()
            if state.startswith(EXEC_TIMEOUT_MARKER):
                state = ""
            elif "not found" in state.lower():
                return  # no systemd in this image; nothing to wait for
            if want_active and state == "active":
                return
            if (
                not want_active
                and state
                and state
                not in {
                    "active",
                    "activating",
                    "deactivating",
                    "reloading",
                }
            ):
                return
            if time.monotonic() >= deadline:
                return
            time.sleep(_SERVICE_POLL_SEC)

    def netstat(self, host_name: str, args: str = "-tuln") -> str:
        """
        Run netstat command on a host with given arguments.
        Example: -s for statistics, -tuln for listening ports.
        """
        command = f"netstat {args}"
        return self.exec_cmd(host_name, command)

    def ip_addr_statistics(self, host_name: str) -> str:
        """
        Get IP address statistics of a host.
        """
        command = "ip -s addr"
        return self.exec_cmd(host_name, command)

    def ethtool(self, host_name: str, interface: str, args: str = "") -> str:
        """
        Run ethtool command on a specific interface of a host with given arguments.
        """
        command = f"ethtool {interface} {args}"
        return self.exec_cmd(host_name, command)

    def curl_web_test(self, host_name: str, url: str, times: int = 5) -> str:
        """
        Perform a curl web test to a URL for several times and return timing statistics.
        """
        times = validate_curl_times(times)
        command = curl_web_test_command(url)
        res = ""
        for _ in range(times):
            res += self.exec_cmd(host_name, command) + "\n"
        return res.strip()

    def ps(self, host_name: str, args: str = "aux") -> str:
        """
        Run ps command on a host with given arguments.
        Example: aux for all processes.
        """
        command = f"ps {args}"
        return self.exec_cmd(host_name, command)
