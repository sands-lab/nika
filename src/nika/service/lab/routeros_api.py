"""Shared MikroTik RouterOS routing API for Kathara labs."""

from __future__ import annotations

from nika.runtime.shared.shell import router_cli_argument
from nika.runtime.spec import (
    ROUTEROS_CLI_COMMAND as CLI_COMMAND,
)
from nika.runtime.spec import (
    ROUTEROS_MGMT_ADDR as MGMT_ADDR,
)
from nika.runtime.spec import (
    ROUTEROS_MGMT_PASSWORD as MGMT_PASSWORD,
)
from nika.runtime.spec import (
    ROUTEROS_MGMT_USER as MGMT_USER,
)
from nika.service.lab.protocols import CommandExecutor

__all__ = [
    "CLI_COMMAND",
    "MGMT_ADDR",
    "MGMT_PASSWORD",
    "MGMT_USER",
    "RouterOSAPIMixin",
]


class RouterOSAPIMixin(CommandExecutor):
    """RouterOS operations via ``exec_cmd`` over an internal, docker-exec-only SSH hop."""

    def routeros_exec(self, device_name: str, command: str) -> str:
        """Run one RouterOS command; it cannot reach the wrapper's shell."""
        return self.exec_cmd(
            device_name, CLI_COMMAND.format(command=router_cli_argument(command))
        )
