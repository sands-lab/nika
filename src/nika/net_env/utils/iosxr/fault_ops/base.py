"""Shared CLI execution, config commit/restore, and interface helpers for IOS XR."""

from __future__ import annotations

import re

from nika.failures.support.router_ops import RouterFaultOps
from nika.net_env.utils.iosxr.common import (
    build_xr_config_command,
    build_xr_file_command,
    iosxr_interface,
)
from nika.service.lab.iosxr_api import CLI_COMMAND

# Interface ACL a misconfigured transit filter would carry; the name says
# nothing about what it drops.
_FILTER_ACL = "TRANSIT-FILTER"
_ADDRESSED_INTERFACE = re.compile(
    r"^(GigabitEthernet\S+)\s+(\d+\.\d+\.\d+\.\d+)\s", re.MULTILINE
)
_ROUTE_PREFIX = re.compile(
    r"^(\S+(?: [A-Z][A-Z0-9]?)?)\s+(\d+\.\d+\.\d+\.\d+/\d+)\s", re.MULTILINE
)
_ROUTER_BGP = re.compile(r"^router bgp (\d+)", re.MULTILINE)

# XR commits and configuration replacement can take minutes on a loaded host.
_CONFIG_TIMEOUT_SEC = 300


def _replace_command(running: str) -> str:
    """Replace the running configuration with ``show running-config`` output."""
    lines = running.splitlines()
    start = next(
        (i for i, line in enumerate(lines) if line.startswith("!! IOS XR")), None
    )
    if start is None or not any(line == "end" for line in lines[start:]):
        raise ValueError("Unrecognized IOS XR running configuration")
    config = "\n".join(lines[start:]) + "\n"
    return build_xr_file_command(config, 'xrreplace "$xr_config_file"')


class IosxrFaultOpsBase(RouterFaultOps):
    """Base IOS XR (XRd) provider with CLI execution and config backup/restore."""

    profile = "iosxr"
    port_follows_link = False

    def _show(self, command: str) -> str:
        output = self.runtime.exec(
            self.node, CLI_COMMAND.format(command=command), timeout=90
        )
        if (
            output.startswith("[TIMEOUT]")
            or re.search(r"invalid input|syntax error|unknown command", output, re.I)
            or (command.startswith("show ") and not output.strip())
        ):
            raise RuntimeError(f"IOS XR command failed on {self.node}: {command}")
        return output

    def _apply(self, *lines: str) -> None:
        self._exec(build_xr_config_command(lines))

    def _exec(self, command: str) -> str:
        result = self.runtime.exec(self.node, command, timeout=_CONFIG_TIMEOUT_SEC)
        if re.search(
            r"^\[TIMEOUT\]|invalid input|syntax error|failed to commit|no such file or directory",
            result,
            re.I | re.M,
        ):
            raise RuntimeError(
                f"IOS XR configuration operation failed on {self.node}: {result.strip()}"
            )
        return result

    def _xr_interface(self, interface: str) -> str:
        return (
            iosxr_interface(interface)
            if re.fullmatch(r"eth\d+|lo", interface)
            else interface
        )

    def _addressed_interfaces(self) -> list[tuple[str, str]]:
        return _ADDRESSED_INTERFACE.findall(self._show("show ipv4 interface brief"))

    def save_config(self) -> str:
        saved = self._exec("/pkg/bin/xr_cli 'show running-config'")
        if not saved.strip():
            raise ValueError(f"Unreadable IOS XR configuration on {self.node!r}")
        return saved

    def restore_config(self, saved: str) -> None:
        # XRd cannot remove one BGP instance and create another in one commit;
        # the replace then leaves no BGP at all. Remove a renumbered one first.
        running = _ROUTER_BGP.search(self.save_config())
        wanted = _ROUTER_BGP.search(saved)
        if running and (wanted is None or running[1] != wanted[1]):
            self._exec(
                build_xr_file_command(
                    f"no router bgp {running[1]}\nend\n",
                    'xrapply "$xr_config_file"',
                )
            )
        self._exec(_replace_command(saved))
