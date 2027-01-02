"""Shared MikroTik RouterOS routing API for Kathara labs."""

from __future__ import annotations

from nika.platforms.routeros.common import CLI_COMMAND
from nika.runtime.shared.shell import router_cli_argument
from nika.service.lab.protocols import CommandExecutor

__all__ = [
    "CLI_COMMAND",
    "RouterOSAPIMixin",
]


class RouterOSAPIMixin(CommandExecutor):
    """RouterOS operations via ``exec_cmd`` over an internal, docker-exec-only SSH hop."""

    def routeros_exec(self, device_name: str, command: str) -> str:
        """Run one RouterOS command; it cannot reach the wrapper's shell."""
        return self.exec_cmd(
            device_name, CLI_COMMAND.format(command=router_cli_argument(command))
        )
