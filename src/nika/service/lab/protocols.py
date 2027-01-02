"""Protocols shared by backend-neutral lab service APIs."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from docker.models.containers import Container


class RuntimeCommands(Protocol):
    """The runtime operations used to implement a lab service."""

    @property
    def backend(self) -> str: ...
    @property
    def lab_name(self) -> str: ...
    def exec(self, node: str, cmd: str, *, timeout: float = 10.0) -> str: ...
    def list_nodes(self) -> list[str]: ...
    def get_container(self, node: str) -> Container: ...


class CommandExecutor(Protocol):
    """A host command runner, including telemetry tools without a backend."""

    def exec_cmd(self, host_name: str, command: str, timeout: float = 10) -> str: ...


@runtime_checkable
class SupportsExec(CommandExecutor, Protocol):
    @property
    def backend(self) -> str: ...
