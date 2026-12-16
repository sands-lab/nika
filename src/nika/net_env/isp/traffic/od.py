"""Map TrafficMatrixSeries intervals to OD dicts for stub hosts."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from nika.net_env.isp.traffic.models import TrafficMatrixSeries


def series_to_od_dicts(
    series: TrafficMatrixSeries,
    *,
    scale: float = 1.0,
    device_by_node: Mapping[str, str] | None = None,
    inventory: Mapping[str, Any] | None = None,
) -> list[dict[str, dict[str, int]]]:
    """Convert each interval into ``{pc_src: {pc_dst: rate_int}}``.

    Rates are ``max(1, round(raw * scale))`` when positive after scaling.
    """
    return series.to_od_dicts(
        scale=scale, device_by_node=device_by_node, inventory=inventory
    )
