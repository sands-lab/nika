"""Shared host interface API for Kathara and Containerlab labs."""

from __future__ import annotations

from nika.service.lab.protocols import CommandExecutor


class IntfAPIMixin(CommandExecutor):
    """Host interface operations via ``exec_cmd``."""

    def intf_show(self, host_name: str, interface: str) -> str:
        """Show the status of a specific interface of a host."""
        return self.exec_cmd(host_name, f"ip addr show {interface}")
