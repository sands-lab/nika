"""Resource-class classification for benchmark task rows."""

from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
from typing import Any

from nika.engine_protocol import ResourceClass as ResourceClass

CLASS_CLAB: ResourceClass = "clab"
CLASS_K8S: ResourceClass = "k8s"
CLASS_LARGE: ResourceClass = "large"
CLASS_LIGHT: ResourceClass = "light"

HEAVY_CLASSES: frozenset[ResourceClass] = frozenset(
    {CLASS_CLAB, CLASS_K8S, CLASS_LARGE}
)


@lru_cache(maxsize=1)
def _scenarios():
    from nika.net_env.net_env_pool import list_all_net_envs

    return list_all_net_envs()


@lru_cache(maxsize=1)
def _heavy_profiles() -> frozenset[str]:
    from nika.platforms import heavy_resource_profiles

    return heavy_resource_profiles()


def resource_class_for_row(
    row: Mapping[str, Any], *, case_key: str = ""
) -> ResourceClass:
    """Classify a benchmark case row for admission control."""
    spec = _scenarios().get(str(row.get("scenario") or ""))
    # Older ISP rows can encode the backend only in the task identifier.
    if (
        str(row.get("backend") or "") == "containerlab"
        or (spec is not None and spec.supported_backends == ("containerlab",))
        or "containerlab" in str(row.get("case_key", case_key) or "")
        or "containerlab" in str(row.get("task_id") or "")
    ):
        return CLASS_CLAB
    if (spec is not None and spec.heavy_lab) or str(
        row.get("device_profile") or ""
    ).lower() in _heavy_profiles():
        return CLASS_K8S
    if str(row.get("topo_size") or row.get("topo") or "").strip().lower() == "l":
        return CLASS_LARGE
    return CLASS_LIGHT
