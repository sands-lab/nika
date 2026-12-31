"""Shared Cisco IOS-XR (XRd) routing API for Kathara labs."""

from __future__ import annotations

import base64
import re

from nika.platforms.iosxr.common import (
    CLI_COMMAND as CLI_COMMAND,
)
from nika.platforms.iosxr.common import (
    bgp_networks,
)
from nika.platforms.iosxr.common import (
    rewrite_router_bgp_asn as _rewrite_router_bgp_asn,
)
from nika.runtime.shared.shell import router_cli_argument
from nika.service.lab.protocols import CommandExecutor

# ``run`` and ``bash`` leave the XR CLI for the container's Linux shell. XR
# accepts abbreviations, ``do`` may precede either word, and `;` or `|` can
# chain another command.
_XR_SHELL = re.compile(
    r"(?:^|[;|])\s*(?:do\s+)?(?:run?|bash?|ba)(?=[\s;|]|$)",
    re.IGNORECASE,
)

_ASN_FROM_SUMMARY = re.compile(r"local AS number\s+(\d+)", re.IGNORECASE)
_ASN_FROM_RUN = re.compile(r"^router bgp\s+(\d+)\b", re.MULTILINE)


def _single_quote(value: str) -> str:
    # nika's exec wrapping over-escapes double quotes (turns them into stray
    # tokens), so nested arguments must stay single-quoted all the way down;
    # this is the standard POSIX close/insert-literal-quote/reopen trick.
    return "'" + value.replace("'", "'\\''") + "'"


class IOSXRAPIMixin(CommandExecutor):
    """XRd Control Plane operations via ``exec_cmd``."""

    def iosxr_exec(self, device_name: str, command: str, timeout: float = 60) -> str:
        """Run one XR CLI command; it cannot reach the container's shell."""
        if command.lstrip().startswith("-"):
            raise ValueError("iosxr_exec does not accept leading option flags.")
        if _XR_SHELL.search(command):
            raise ValueError("iosxr_exec runs XR CLI commands, not a Linux shell.")
        return self.exec_cmd(
            device_name,
            CLI_COMMAND.format(command=router_cli_argument(command)),
            timeout=timeout,
        )

    def iosxr_get_bgp_conf(self, device_name: str) -> str:
        return self.iosxr_exec(
            device_name, "show running-config router bgp", timeout=90
        )

    def iosxr_show_running_config(self, device_name: str) -> str:
        return self.iosxr_exec(device_name, "show running-config", timeout=90)

    def iosxr_apply_config(self, device_name: str, config_lines: list[str]) -> str:
        return self._iosxr_write_apply_file(device_name, config_lines)

    def iosxr_get_bgp_asn_number(self, device_name: str) -> int:
        summary = self.iosxr_exec(device_name, "show bgp summary", timeout=90)
        match = _ASN_FROM_SUMMARY.search(summary)
        if match:
            return int(match.group(1))
        conf = self.iosxr_get_bgp_conf(device_name)
        match = _ASN_FROM_RUN.search(conf)
        if match:
            return int(match.group(1))
        full = self.iosxr_show_running_config(device_name)
        match = _ASN_FROM_RUN.search(full)
        if match:
            return int(match.group(1))
        raise RuntimeError(
            f"Could not determine BGP ASN on IOS-XR device {device_name!r}. "
            f"summary={summary!r} conf={conf!r}"
        )

    def iosxr_set_bgp_asn(self, device_name: str, asn: int) -> None:
        """Replace the local BGP ASN via two-step ``xrapply`` (remove, then recreate).

        Mixing ``no router bgp`` and a new ``router bgp`` in one apply fails on
        XRd (BGP instance race). Apply the remove and recreate as separate files.
        """
        current = self.iosxr_get_bgp_asn_number(device_name)
        if current == asn:
            return
        conf = self.iosxr_get_bgp_conf(device_name)
        rebuilt = _rewrite_router_bgp_asn(conf, current, asn)
        self._iosxr_write_apply_file(device_name, [f"no router bgp {current}", "end"])
        self._iosxr_write_apply_file(device_name, [*rebuilt, "end"])

    def _iosxr_write_apply_file(
        self,
        device_name: str,
        config_lines: list[str],
    ) -> str:
        # The applied file is removed right away: a leftover config file on the
        # router would show the injected change to anyone reading its filesystem.
        path = "/tmp/.xrapply.cfg"
        body = "\n".join(config_lines) + "\n"
        b64 = base64.b64encode(body.encode()).decode("ascii")
        inner = (
            f"echo {_single_quote(b64)} | base64 -d > {_single_quote(path)}; "
            f"source /pkg/bin/ztp_helper.sh; xrapply {_single_quote(path)}; "
            f"rc=$?; rm -f {_single_quote(path)}; exit $rc"
        )
        command = f"/bin/bash -c {_single_quote(inner)}"
        return self.exec_cmd(device_name, command, timeout=120)

    def iosxr_list_bgp_networks(self, device_name: str) -> list[str]:
        conf = self.iosxr_get_bgp_conf(device_name)
        return bgp_networks(conf)

    def iosxr_withdraw_bgp_prefix(self, device_name: str, prefix: str) -> None:
        asn = self.iosxr_get_bgp_asn_number(device_name)
        self._iosxr_write_apply_file(
            device_name,
            [
                f"router bgp {asn}",
                " address-family ipv4 unicast",
                f"  no network {prefix}",
                " !",
                "!",
                "end",
            ],
        )
