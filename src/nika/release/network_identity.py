"""Identify equivalent network deployments across router platforms."""

from __future__ import annotations

import json
from typing import Any

from nika.net_env.net_env_pool import (
    resolve_scenario_topo_size,
    scenario_family,
    scenario_topology,
)
from nika.task_identity import task_id_for_row

MAIN_SLICES = frozenset({"core", "healthy"})
DATASET_METADATA_FIELDS = ("slice", "router_platform", "vendor_tier", "base_task_id")
MATCH_FIELDS = ("igp", "bgp_mode", "rpki", "traffic", "telemetry", "objectives")


def catalog_graph(scenario: str) -> tuple[str, str] | None:
    """Identity shared by every scenario that deploys the same catalog topology."""
    topology = scenario_topology(scenario)
    if topology is None:
        return None
    return f"{scenario_family(scenario)}_graph", topology


def network_identity(row: dict[str, Any]) -> tuple[str, str]:
    """Group all vendors, backends and protocol variants of one graph and size."""
    scenario = str(row["scenario"])
    if (graph := catalog_graph(scenario)) is not None:
        return graph
    size = resolve_scenario_topo_size(scenario, row.get("topo_size") or None)
    return scenario, size or "fixed"


def twin_signature(row: dict[str, Any]) -> tuple[Any, ...]:
    """A twin may change only the backend and platform of its core base."""
    return (
        network_identity(row),
        row["scenario"],
        row["failure"],
        json.dumps({k: row.get(k) for k in ("inject", *MATCH_FIELDS)}, sort_keys=True),
    )


def validate_vendor_twins(rows: list[dict[str, Any]]) -> None:
    cores = {
        task_id_for_row(row): row for row in rows if row.get("slice", "core") == "core"
    }
    for row in rows:
        if row.get("slice", "core") not in MAIN_SLICES | {"vendor_twin"}:
            raise ValueError(f"Unknown task slice: {row['slice']!r}")
        base_id = row.get("base_task_id")
        if row.get("slice") == "vendor_twin":
            base = cores.get(base_id) if base_id is not None else None
            if (
                base is None
                or (base.get("device_profile") or "frr") != "frr"
                or row.get("device_profile")
                not in {"iosxr", "routeros", "sonic", "nokia_srlinux"}
                or row.get("router_platform") != row.get("device_profile")
                or row.get("vendor_tier") not in {"A", "C"}
                or twin_signature(row) != twin_signature(base)
            ):
                raise ValueError("Vendor twin requires a matching core base_task_id")
        elif base_id is not None:
            raise ValueError("Only vendor twins accept base_task_id")
