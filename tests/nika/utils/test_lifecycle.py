"""Lifecycle stage rows in nika.jsonl (stage_start / stage_end)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nika.utils.lifecycle import LifecycleTrace, close_open_stages, open_stages

pytestmark = pytest.mark.unit


def _rows(session_dir: Path) -> list[dict]:
    lines = (session_dir / "nika.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def _trace(session_dir: Path | None) -> LifecycleTrace:
    return LifecycleTrace(
        trial_id="case__t01",
        run_id="run-1",
        setup_mode="fresh",
        session_dir=session_dir,
    )


def test_stage_pairs_carry_identity_status_and_duration(tmp_path: Path) -> None:
    trace = _trace(None)
    trace.start("setup")
    trace.attach(tmp_path)  # Rows held before the trial directory existed.
    trace.end("setup")
    with pytest.raises(RuntimeError):
        with trace.stage("prepare"):
            raise RuntimeError("injection failed")
    with pytest.raises(KeyboardInterrupt):
        with trace.stage("agent"):
            raise KeyboardInterrupt

    rows = _rows(tmp_path)
    assert [(r["event"], r["data"]["stage"]) for r in rows] == [
        ("stage_start", "setup"),
        ("stage_end", "setup"),
        ("stage_start", "prepare"),
        ("stage_end", "prepare"),
        ("stage_start", "agent"),
        ("stage_end", "agent"),
    ]
    for row in rows:
        assert row["data"]["trial_id"] == "case__t01"
        assert row["data"]["run_id"] == "run-1"
        assert row["data"]["setup_mode"] == "fresh"
    ends = [r for r in rows if r["event"] == "stage_end"]
    assert [e["data"]["status"] for e in ends] == ["ok", "error", "aborted"]
    assert all(e["duration_ms"] >= 0 for e in ends)
    assert ends[1]["level"] == "WARNING"
    assert ends[1]["data"]["error"] == "RuntimeError: injection failed"
    assert rows[0]["data"]["span_id"] == ends[0]["data"]["span_id"]
    assert open_stages(tmp_path) == []


def test_timeout_closes_open_stage_once(tmp_path: Path) -> None:
    worker = _trace(tmp_path)
    worker.start("agent")

    with (tmp_path / "nika.jsonl").open("a") as log:
        log.write(
            '{"event":"stage_start","data":"malformed"}\n{"event":"stage_start","data":{"span_id":[]}}\n'
        )
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "nika.jsonl").symlink_to(tmp_path / "nika.jsonl")
    assert close_open_stages(linked, "timeout") == 0

    # The batch runner ends the stage before it stops the worker ...
    assert close_open_stages(tmp_path, "timeout", error="case timeout") == 1
    # ... so the worker's own end on SIGTERM adds no second row.
    worker.end("agent", SystemExit(143))

    ends = [r for r in _rows(tmp_path) if r["event"] == "stage_end"]
    assert len(ends) == 1
    assert ends[0]["data"]["status"] == "timeout"
    assert ends[0]["data"]["stage"] == "agent"
    assert ends[0]["data"]["trial_id"] == "case__t01"
    assert open_stages(tmp_path) == []
