"""Shared CLI transport, port mapping, and config snapshot helpers for RouterOS."""

from __future__ import annotations

import re
import sys

from nika.failures.support.router_ops import RouterFaultOps
from nika.net_env.utils.routeros.common import (
    routeros_container_interface,
    routeros_port,
    routeros_restore_script,
)
from nika.net_env.utils.routeros.parse import CLI_ERROR, routeros_terse_rows
from nika.service.lab.routeros_api import CLI_COMMAND as _DEFAULT_CLI_COMMAND

_DURATION = re.compile(r"(\d+)(ms|w|d|h|m|s)")
_UNITS = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1, "ms": 0.001}


def _cli_command_template() -> str:
    pkg = sys.modules.get("nika.net_env.utils.routeros.fault_ops")
    return (
        getattr(pkg, "CLI_COMMAND", _DEFAULT_CLI_COMMAND)
        if pkg
        else _DEFAULT_CLI_COMMAND
    )


class RouterOsFaultOpsBase(RouterFaultOps):
    """Base RouterOS provider with CLI execution, row parsing, and config backup."""

    profile = "routeros"

    def __init__(self, runtime, node: str):
        super().__init__(runtime, node)
        # Commands that remove what a fault added outside the restored menus.
        self._undo_commands: list[str] = []

    def _cli(self, command: str) -> str:
        cli = _cli_command_template().format(command=command)
        output = self.runtime.exec(
            self.node,
            f"( {cli} ) || printf '\n[ROUTEROS_COMMAND_FAILED]\n'",
            timeout=30,
        )
        if output.startswith("[TIMEOUT]"):
            raise RuntimeError(f"RouterOS command timed out on {self.node}: {command}")
        if "[ROUTEROS_COMMAND_FAILED]" in output or CLI_ERROR.search(output):
            raise RuntimeError(
                f"RouterOS command failed on {self.node}: {output.strip()}"
            )
        return output

    def _rows(self, command: str) -> list[dict[str, str]]:
        return routeros_terse_rows(self._cli(command))

    def _port(self, interface: str) -> str:
        """Map a container interface to its RouterOS port; keep other names."""
        if re.fullmatch(r"eth\d+", interface):
            # The environment decides the layout: a converted router's ``ethN``
            # is ``ether{N+2}``, an ISP router's is ``ether{N+1}``. Runtimes
            # without a Kathara environment only run reserved-layout routers.
            net_env = getattr(self.runtime, "_net_env", None)
            return routeros_port(net_env, self.node, interface)
        return interface

    def _container_interface(self, port: str) -> str | None:
        net_env = getattr(self.runtime, "_net_env", None)
        return routeros_container_interface(net_env, self.node, port)

    def _filter_rules(self) -> list[dict[str, str]]:
        return self._rows("/ip/firewall/filter/print terse")

    def save_config(self) -> str:
        saved = self._cli("/export terse")
        if not saved.strip():
            raise ValueError(f"Unreadable RouterOS configuration on {self.node!r}")
        return saved

    def restore_config(self, saved: str) -> None:
        script = routeros_restore_script(saved, self._cli("/export terse"))
        if script:
            self._cli(script)
        while self._undo_commands:
            self._cli(self._undo_commands[0])
            del self._undo_commands[0]
