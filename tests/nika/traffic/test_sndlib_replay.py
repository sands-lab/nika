"""Unit tests for SNDlib traffic replay without net_env reverse imports."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nika.net_env.isp.traffic.models import (
    TrafficFlow,
    TrafficInterval,
    TrafficMatrixSeries,
)
from nika.traffic import sndlib_replay
from nika.traffic.sndlib_replay import SndlibTrafficReplayer

pytestmark = pytest.mark.unit


def test_sndlib_replay_has_zero_net_env_imports() -> None:
    tree = ast.parse(Path(sndlib_replay.__file__).read_text(encoding="utf-8"))
    net_env_imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            net_env_imports.extend(
                a.name for a in node.names if a.name.startswith("nika.net_env")
            )
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module
            and node.module.startswith("nika.net_env")
        ):
            net_env_imports.append(node.module)
    assert net_env_imports == []


def test_replay_with_isp_series_preserves_order_and_inventory_ips() -> None:
    series = TrafficMatrixSeries(
        topology="abilene",
        source="demands",
        intervals=(
            TrafficInterval(
                index=0,
                duration_sec=5,
                flows=(TrafficFlow("N1", "N2", 10.0),),
            ),
            TrafficInterval(index=1, duration_sec=3, flows=()),
            TrafficInterval(
                index=2,
                duration_sec=7,
                flows=(TrafficFlow("N2", "N1", 20.0),),
            ),
        ),
    )
    inventory = {
        "nodes": [
            {"node_id": "N1", "device": "r1"},
            {"node_id": "N2", "device": "r2"},
        ],
        "hosts": [
            {"host": "pc_r1", "address": "10.254.0.1/24"},
            {"host": "pc_r2", "address": "10.254.0.2/24"},
        ],
    }

    fake_od = MagicMock()
    fake_od.astart_generate_traffic = AsyncMock(return_value=[{"ok": True}])
    with patch("nika.traffic.sndlib_replay.ODFLowGenerator", return_value=fake_od):
        replayer = SndlibTrafficReplayer(MagicMock())
        results = replayer.replay(series, scale=2.0, inventory=inventory)

    assert len(results) == 3
    assert results[0]["index"] == 0
    assert results[0]["duration_sec"] == 5
    assert results[0]["flow_pairs"] == 1
    assert results[1] == {
        "index": 1,
        "skipped": True,
        "reason": "empty_od",
        "duration_sec": 3,
    }
    assert results[2]["index"] == 2
    assert results[2]["duration_sec"] == 7

    first_call, second_call = fake_od.astart_generate_traffic.call_args_list
    assert first_call.args[0] == {"pc_r1": {"pc_r2": 20}}
    assert first_call.kwargs["host_ips"] == {
        "pc_r1": "10.254.0.1",
        "pc_r2": "10.254.0.2",
    }
    assert second_call.args[0] == {"pc_r2": {"pc_r1": 40}}


def test_replay_accepts_preconverted_od_dicts_and_background_mode() -> None:
    @dataclass(frozen=True)
    class _Interval:
        duration_sec: int

    class _CustomSeries:
        intervals = (_Interval(4), _Interval(6))

        def to_od_dicts(self, *, scale: float = 1.0, inventory=None):
            raise AssertionError("preconverted od_dicts should bypass to_od_dicts")

    fake_od = MagicMock()
    fake_od.start_traffic_background.return_value = ["lbl-1"]
    with (
        patch("nika.traffic.sndlib_replay.ODFLowGenerator", return_value=fake_od),
        patch("nika.traffic.sndlib_replay.time.sleep") as sleep,
    ):
        replayer = SndlibTrafficReplayer(MagicMock())
        results = replayer.replay(
            _CustomSeries(),
            od_dicts=[{"h1": {"h2": 50}}, {"h2": {"h1": 80}}],
            max_intervals=1,
            background=True,
        )

    assert len(results) == 1
    assert results[0]["background"] is True
    assert results[0]["labels"] == ["lbl-1"]
    assert results[0]["duration_sec"] == 4
    sleep.assert_called_once_with(4)
