"""SdnFabricCapability implementation for sdn_l3_clos."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from nika.net_env.sdn_l3_clos import symptom_probes as _symptom_probes
from nika.net_env.sdn_l3_clos.fabric_manager import (
    get_openflow_listen_ports as _get_openflow_listen_ports,
)
from nika.net_env.sdn_l3_clos.fabric_manager import (
    set_openflow_listen_ports as _set_openflow_listen_ports,
)
from nika.net_env.sdn_l3_clos.fabric_manager.apply import (
    onos_batch_resilient as _onos_batch_resilient,
)
from nika.net_env.sdn_l3_clos.fabric_manager.apply import (
    onos_flow_snapshot as _onos_flow_snapshot,
)
from nika.net_env.sdn_l3_clos.fabric_manager.apply import (
    onos_get as _onos_get,
)
from nika.net_env.sdn_l3_clos.fabric_manager.apply import (
    onos_group_snapshot as _onos_group_snapshot,
)
from nika.net_env.sdn_l3_clos.fabric_manager.apply import (
    wait_for_of_sessions as _wait_for_of_sessions,
)
from nika.net_env.sdn_l3_clos.fabric_manager.apply import (
    wait_for_onos as _wait_for_onos,
)
from nika.net_env.sdn_l3_clos.switches import (
    device_id_for_switch as _device_id_for_switch,
)
from nika.net_env.sdn_l3_clos.switches import (
    onos_post_flow as _onos_post_flow,
)
from nika.net_env.sdn_l3_clos.switches import (
    switch_controller_state as _switch_controller_state,
)

if TYPE_CHECKING:
    from nika.runtime.base import LabRuntime


class SdnFabricAdapter:
    """Capability adapter exposing ONOS/OVS SDN Clos operations to failures."""

    def __init__(self, env: Any) -> None:
        self._env = env

    def onos_flow_snapshot(self, runtime: LabRuntime) -> dict[str, Any]:
        return _onos_flow_snapshot(runtime)

    def onos_group_snapshot(self, runtime: LabRuntime) -> dict[str, Any]:
        return _onos_group_snapshot(runtime)

    def onos_batch_resilient(
        self,
        runtime: LabRuntime,
        ops: list[tuple[str, str, dict[str, Any] | None]],
        *,
        operation: str,
        retries: int = 5,
    ) -> str:
        return _onos_batch_resilient(runtime, ops, operation=operation, retries=retries)

    def onos_get(self, runtime: LabRuntime, path: str, *, timeout: float = 30.0) -> str:
        return _onos_get(runtime, path, timeout=timeout)

    def wait_for_onos(
        self,
        runtime: LabRuntime,
        *,
        timeout_sec: float = 180.0,
        stable_checks: int = 3,
    ) -> bool:
        return _wait_for_onos(
            runtime, timeout_sec=timeout_sec, stable_checks=stable_checks
        )

    def wait_for_of_sessions(
        self, runtime: LabRuntime, model: Any, *, timeout_sec: float = 180.0
    ) -> bool:
        return _wait_for_of_sessions(runtime, model, timeout_sec=timeout_sec)

    def get_openflow_listen_ports(self, runtime: LabRuntime) -> list[int] | None:
        return _get_openflow_listen_ports(runtime)

    def set_openflow_listen_ports(self, runtime: LabRuntime, ports: list[int]) -> str:
        return _set_openflow_listen_ports(runtime, ports)

    def device_id_for_switch(self, switch: str) -> str:
        return _device_id_for_switch(switch)

    def onos_post_flow(
        self, runtime: LabRuntime, device: str, body: dict[str, Any]
    ) -> None:
        return _onos_post_flow(runtime, device, body)

    def switch_controller_state(self, runtime: LabRuntime) -> dict[str, dict[str, str]]:
        return _switch_controller_state(runtime, self._env)

    def symptom_probes(self) -> Any:
        return _symptom_probes
