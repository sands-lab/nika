"""Resource-class classification for benchmark task rows."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from nika.net_env.net_env_pool import list_all_net_envs

ResourceClass = str  # "clab" | "k8s" | "large" | "light"

_SCENARIOS = list_all_net_envs()

CLASS_CLAB = "clab"
CLASS_K8S = "k8s"
CLASS_LARGE = "large"
CLASS_LIGHT = "light"

HEAVY_CLASSES = frozenset({CLASS_CLAB, CLASS_K8S, CLASS_LARGE})


def resource_class_for_row(
    row: Mapping[str, Any], *, case_key: str = ""
) -> ResourceClass:
    """Classify a benchmark case row for admission control."""
    spec = _SCENARIOS.get(str(row.get("scenario") or ""))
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
    ).lower() in {"iosxr", "routeros"}:
        return CLASS_K8S
    if str(row.get("topo_size") or row.get("topo") or "").strip().lower() == "l":
        return CLASS_LARGE
    return CLASS_LIGHT
