"""Adapters that expose LabRuntime to backend-neutral lab service APIs."""

from __future__ import annotations

from nika.service.lab.frr_api import FRRAPIMixin
from nika.service.lab.intf_api import IntfAPIMixin
from nika.service.lab.iosxr_api import IOSXRAPIMixin
from nika.service.lab.k8s_api import K8sAPIMixin
from nika.service.lab.nft_api import NFTableMixin
from nika.service.lab.protocols import CommandExecutor, RuntimeCommands
from nika.service.lab.semantic_mixin import SemanticOpsMixin
from nika.service.lab.tc_api import TCMixin


class BoundCommands:
    """Execute telemetry queries through an existing host API."""

    def __init__(self, api: CommandExecutor) -> None:
        self._api = api

    def exec_cmd(self, host_name: str, command: str, timeout: float = 10) -> str:
        return self._api.exec_cmd(host_name, command, timeout=timeout)


class LabRuntimeExecAdapter:
    """Bridge ``LabRuntime.exec`` to the ``exec_cmd`` protocol."""

    def __init__(self, runtime: RuntimeCommands) -> None:
        self._runtime = runtime

    @property
    def backend(self) -> str:
        return self._runtime.backend

    @property
    def lab_name(self) -> str:
        return self._runtime.lab_name

    def exec_cmd(self, host_name: str, command: str, timeout: float = 10) -> str:
        return self._runtime.exec(host_name, command, timeout=timeout)

    def list_nodes(self) -> list[str]:
        return self._runtime.list_nodes()

    def get_container(self, node: str):
        return self._runtime.get_container(node)


class LabRuntimeLabAPI(
    LabRuntimeExecAdapter,
    SemanticOpsMixin,
    TCMixin,
    IntfAPIMixin,
    NFTableMixin,
    FRRAPIMixin,
    IOSXRAPIMixin,
    K8sAPIMixin,
):
    """Shared semantic and traffic-control API backed by ``LabRuntime``."""

    def uses_srl_router(self, device_name: str) -> bool:
        return False


def node_status_from_container(container) -> str:
    container.reload()
    return str(container.status)
