"""P4GatewayCapability implementation for p4_dc_gateway."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from nika.net_env.p4_dc_gateway import l4_lb as _l4_lb
from nika.net_env.p4_dc_gateway import symptom_probes as _symptom_probes
from nika.net_env.p4_dc_gateway.control import build_gateway_intent
from nika.net_env.p4_dc_gateway.fault_writes import (
    read_table as _read_table,
)
from nika.net_env.p4_dc_gateway.fault_writes import (
    require_gateway_model,
)
from nika.net_env.p4_dc_gateway.fault_writes import (
    set_ecn_threshold as _set_ecn_threshold,
)
from nika.net_env.p4_dc_gateway.fault_writes import (
    set_icmp_frag_needed_filter as _set_icmp_frag_needed_filter,
)
from nika.net_env.p4_dc_gateway.fault_writes import (
    set_int_mtu as _set_int_mtu,
)
from nika.net_env.p4_dc_gateway.fault_writes import (
    ternary_miss_row as _ternary_miss_row,
)
from nika.net_env.p4_dc_gateway.targets import p4_gateway_port_target, p4_port_options
from nika.net_env.p4_dc_gateway.topology_model import (
    CONNECTION_LEARNING_DELAY_MS,
    POOL_UPDATE_INTERVAL_SEC,
)

if TYPE_CHECKING:
    from nika.net_env.targets import InjectTargetContext
    from nika.runtime.base import LabRuntime


class P4GatewayAdapter:
    """Capability adapter exposing P4 gateway operations to failures."""

    def __init__(self, env: Any) -> None:
        self._env = env

    @property
    def model(self) -> Any:
        return require_gateway_model(self._env)

    @property
    def connection_learning_delay_ms(self) -> int:
        return CONNECTION_LEARNING_DELAY_MS

    @property
    def pool_update_interval_sec(self) -> str:
        return POOL_UPDATE_INTERVAL_SEC

    def build_intent(self) -> dict[str, Any]:
        return build_gateway_intent(self.model)

    def read_table(
        self, runtime: LabRuntime, switch: str, table: str
    ) -> list[dict] | None:
        return _read_table(runtime, switch, table)

    def set_icmp_frag_needed_filter(
        self, runtime: LabRuntime, switch: str, enabled: bool = True
    ) -> Any:
        del enabled
        return _set_icmp_frag_needed_filter(runtime, switch)

    def set_int_mtu(self, runtime: LabRuntime, switch: str, port: int, mtu: int) -> Any:
        return _set_int_mtu(runtime, switch, port, mtu)

    def ternary_miss_row(self, *args: Any, **kwargs: Any) -> Any:
        return _ternary_miss_row(*args, **kwargs)

    def set_ecn_threshold(self, *args: Any, **kwargs: Any) -> Any:
        return _set_ecn_threshold(*args, **kwargs)

    def learner_status(self, runtime: LabRuntime, gateway: str) -> dict[str, Any]:
        return _l4_lb.learner_status(runtime, gateway)

    def set_agent_config(self, runtime: LabRuntime, gateway: str, **kwargs: Any) -> Any:
        return _l4_lb.set_agent_config(runtime, gateway, **kwargs)

    def port_target(
        self, ctx: InjectTargetContext, *, gateways_only: bool = False
    ) -> dict[str, str]:
        target = p4_gateway_port_target(ctx, gateways_only=gateways_only)
        if target is None:
            raise ValueError(
                "Gateway fabric model unavailable for port target selection"
            )
        return target

    def port_options(
        self,
        ctx: InjectTargetContext,
        base: dict[str, str],
        *,
        gateways_only: bool = False,
    ) -> list[dict[str, str]]:
        return p4_port_options(ctx, base, gateways_only=gateways_only)

    def incast_target(self, receiver: str) -> dict[str, str]:
        model = self.model
        victim = next(s for s in model.services if s.name == receiver)
        return {
            "host_name": victim.name,
            "probe_dst_ip": victim.ip,
            "observer_device": model.clients[0].name,
        }

    def symptom_probes(self) -> Any:
        return _symptom_probes
