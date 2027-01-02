"""Normalize parsed topology structures into a stable NetworkTopology IR."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import replace
from typing import Literal

from nika.topology.errors import SndlibParseError, SndlibValidationError
from nika.topology.models import (
    NetworkTopology,
    TopoDemand,
    TopoLink,
    TopoNode,
)


def parse_number(raw: str | None, *, field: str, topology: str | None) -> float | None:
    """Read an optional finite value from SNDlib or GraphML."""
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise SndlibParseError(
            f"invalid float for {field!r}: {raw!r}", topology=topology
        ) from exc
    if not math.isfinite(value):
        raise SndlibValidationError(f"{field} must be finite", topology=topology)
    return value


def _unique_sorted_by_id(
    items: list[TopoNode] | list[TopoLink] | list[TopoDemand],
    *,
    kind: str,
    topology: str | None,
) -> tuple:
    seen: set[str] = set()
    duplicates: list[str] = []
    for item in items:
        if item.id in seen:
            duplicates.append(item.id)
        else:
            seen.add(item.id)
    if duplicates:
        uniq = ", ".join(sorted(set(duplicates)))
        raise SndlibValidationError(
            f"duplicate {kind} id(s): {uniq}",
            topology=topology,
        )
    return tuple(sorted(items, key=lambda item: item.id))


def normalize_topology(
    *,
    name: str,
    meta: Mapping[str, str],
    nodes: list[TopoNode],
    links: list[TopoLink],
    demands: list[TopoDemand],
    source_format: Literal["sndlib-xml", "topology-zoo-graphml"] = "sndlib-xml",
) -> NetworkTopology:
    """Sort entities by id and fail on duplicate ids."""
    sorted_nodes = _unique_sorted_by_id(nodes, kind="node", topology=name)
    sorted_links = _unique_sorted_by_id(links, kind="link", topology=name)

    normalized_demands: list[TopoDemand] = []
    for demand in demands:
        paths = tuple(sorted(demand.admissible_paths, key=lambda path: path.id))
        path_ids = [path.id for path in paths]
        if len(path_ids) != len(set(path_ids)):
            raise SndlibValidationError(
                f"duplicate admissible path id(s) in demand {demand.id!r}",
                topology=name,
            )
        normalized_demands.append(
            replace(demand, admissible_paths=paths) if paths else demand
        )
    sorted_demands = _unique_sorted_by_id(
        normalized_demands, kind="demand", topology=name
    )

    return NetworkTopology(
        name=name,
        source_format=source_format,
        meta=dict(meta),
        nodes=sorted_nodes,
        links=sorted_links,
        demands=sorted_demands,
    )
