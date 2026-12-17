"""Shared initialization for failure classes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from nika.net_env.net_env_pool import get_net_env_instance
from nika.runtime.base import LabRuntime
from nika.runtime.factory import runtime_for_net_env

if TYPE_CHECKING:
    from nika.net_env.base import NetworkEnvBase


def init_failure(
    scenario_name: str | None, *, offline: bool = False, **kwargs: Any
) -> tuple[NetworkEnvBase, LabRuntime | None]:
    """Resolve network environment and backend-neutral runtime for a failure."""
    # Session telemetry is attached after construction, not a lab kwarg; faults
    # target the scenario itself, never the telemetry network.
    kwargs.pop("telemetry", None)
    # Background traffic runs on the deployed lab; it is not a lab kwarg either.
    kwargs.pop("traffic", None)
    if scenario_name is None:
        raise ValueError("A scenario name is required to initialize a failure.")
    from nika.net_env.net_env_pool import scenario_topology

    if scenario_topology(scenario_name) is not None:
        # Session metadata records the fixed scale and topology for benchmark
        # sampling, but the canonical scenario ID owns deployment identity.
        kwargs.pop("topo_size", None)
        kwargs.pop("topo", None)
    net_env = get_net_env_instance(scenario_name, **kwargs)
    runtime = kwargs.get("runtime")
    if runtime is None and not offline:
        runtime = runtime_for_net_env(net_env)
        net_env.runtime = runtime
    return net_env, runtime
