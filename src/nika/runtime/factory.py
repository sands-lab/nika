"""Runtime factory helpers for backend resolution."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from nika.runtime.base import LabRuntime
from nika.runtime.meta import meta_get, meta_lab_name, meta_path
from nika.utils.dependencies import require_backend_extra

if TYPE_CHECKING:
    from nika.net_env.base import NetworkEnvBase


def resolve_backend(meta: dict[str, Any] | Any) -> str:
    """Return session backend; infer from scenario when metadata is missing."""
    backend = meta_get(meta, "backend")
    scenario_params = meta_get(meta, "scenario_params") or {}
    scenario_name = meta_get(meta, "scenario_name")

    if backend:
        return str(backend)
    if isinstance(scenario_params, dict) and scenario_params.get("backend"):
        return str(scenario_params["backend"])

    if scenario_name:
        from nika.net_env.net_env_pool import scenario_supported_backends

        try:
            supported = scenario_supported_backends(str(scenario_name))
        except ValueError:
            # A session may outlive its scenario registration.
            supported = []
        if len(supported) == 1:
            return supported[0]

    return "kathara"


def _containerlab_runtime(
    *,
    lab_name: str,
    topology_file: Any,
    runtime_workdir: Any = None,
) -> LabRuntime:
    require_backend_extra("containerlab")
    from nika.runtime.containerlab.runtime import ContainerlabRuntime

    return ContainerlabRuntime(
        lab_name=lab_name,
        topology_file=topology_file,
        runtime_workdir=runtime_workdir,
    )


def _kathara_runtime(net_env: NetworkEnvBase) -> LabRuntime:
    require_backend_extra("kathara")
    from nika.runtime.kathara.runtime import KatharaRuntime

    return KatharaRuntime(net_env)


def runtime_for_session(meta: dict[str, Any] | Any) -> LabRuntime:
    """Build a runtime from persisted session metadata."""
    backend = resolve_backend(meta)
    lab_name = meta_lab_name(meta)
    if backend == "containerlab":
        topology_file = meta_path(meta, "topology_file", scenario_params=True)
        if topology_file is None:
            raise ValueError(f"Containerlab session {lab_name!r} has no topology_file.")
        return _containerlab_runtime(
            lab_name=lab_name,
            topology_file=topology_file,
            runtime_workdir=meta_path(meta, "runtime_workdir", scenario_params=True),
        )
    from nika.net_env.net_env_pool import get_net_env_instance

    scenario_name = meta_get(meta, "scenario_name")
    if scenario_name:
        net_env = get_net_env_instance(
            str(scenario_name),
            lab_name=lab_name,
            backend=backend,
            **net_env_kwargs_for_session(meta),
        )
        return _kathara_runtime(net_env)
    raise ValueError("Kathara runtime requires scenario_name in session metadata.")


def net_env_kwargs_for_session(meta: dict[str, Any] | Any) -> dict[str, Any]:
    """Scenario kwargs for rebuilding a session's network env from its metadata.

    The caller supplies ``lab_name`` and ``backend``.
    """
    scenario_name = meta_get(meta, "scenario_name")
    kwargs: dict[str, Any] = {}
    scenario_params = dict(meta_get(meta, "scenario_params") or {})
    scenario_params.pop("backend", None)
    scenario_params.pop("lab_name", None)
    scenario_params.pop("topology_file", None)
    scenario_params.pop("runtime_workdir", None)
    # Telemetry is attached after construction (``nika.telemetry``), not a lab kwarg.
    scenario_params.pop("telemetry", None)
    # Background traffic is started on the deployed lab, not a lab kwarg.
    scenario_params.pop("traffic", None)
    if scenario_name:
        from nika.net_env.net_env_pool import list_all_net_envs

        spec = list_all_net_envs().get(str(scenario_name))
        if spec is not None:
            # Some scenarios persist benchmark metadata keys in scenario_params
            # that are supplied by the scenario declaration when rebuilding.
            for key in spec.session_metadata_params:
                scenario_params.pop(key, None)
    if scenario_params.get("topo_size") is not None:
        kwargs["topo_size"] = scenario_params.pop("topo_size")
    kwargs.update(scenario_params)
    return kwargs


def runtime_for_net_env(net_env: NetworkEnvBase) -> LabRuntime:
    """Build a runtime for a network environment instance."""
    if net_env.backend == "containerlab":
        if net_env.topology_file is None:
            raise ValueError(f"Containerlab env {net_env.name!r} has no topology_file.")
        if not net_env.name:
            raise ValueError("Containerlab environment has no lab name.")
        return _containerlab_runtime(
            lab_name=net_env.name,
            topology_file=net_env.topology_file,
            runtime_workdir=net_env.runtime_workdir,
        )
    return _kathara_runtime(net_env)
