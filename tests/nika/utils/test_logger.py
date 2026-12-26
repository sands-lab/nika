"""Unit tests for session-bound system logger."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from nika.utils.logger import bind_session_dir, log_event, release_session_dir

pytestmark = pytest.mark.unit


def test_bind_session_dir_accepts_str_and_path(tmp_path: Path) -> None:
    bind_session_dir(str(tmp_path / "a"))
    assert (tmp_path / "a" / "events.jsonl").exists() or (tmp_path / "a").is_dir()
    bind_session_dir(tmp_path / "b")
    assert (tmp_path / "b").is_dir()


def test_log_event_writes_top_level_duration_ms(tmp_path: Path) -> None:
    bind_session_dir(tmp_path)
    log_event("env_verify", "ok", scenario="simple_bgp", duration_ms=12.5)
    rows = [
        json.loads(line)
        for line in (tmp_path / "nika.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) == 1
    assert rows[0]["event"] == "env_verify"
    assert rows[0]["duration_ms"] == 12.5
    assert "duration_ms" not in (rows[0].get("data") or {})
    assert rows[0]["data"]["scenario"] == "simple_bgp"
    assert rows[0]["timestamp"].endswith("+00:00") or rows[0]["timestamp"].endswith("Z")


def test_concurrent_bindings_do_not_cross_write(tmp_path: Path) -> None:
    """Parent threads finalizing different trials each write their own log."""
    import threading

    ready = threading.Barrier(2)

    def _trial(name: str) -> None:
        bind_session_dir(tmp_path / name)
        ready.wait()  # both bound before either logs
        log_event("env_stop", f"stopped {name}")

    threads = [threading.Thread(target=_trial, args=(n,)) for n in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    for name in ("a", "b"):
        lines = (tmp_path / name / "nika.jsonl").read_text(encoding="utf-8")
        rows = [json.loads(line) for line in lines.splitlines() if line.strip()]
        assert [row["message"] for row in rows] == [f"stopped {name}"]


def test_module_warnings_and_tracebacks_reach_the_session_log(tmp_path: Path) -> None:
    bind_session_dir(tmp_path)
    logger = logging.getLogger("nika.some_module")
    logger.info("routine detail")
    try:
        raise ValueError("bad reply")
    except ValueError:
        logger.warning("probe failed", exc_info=True)
    (row,) = [
        json.loads(line)
        for line in (tmp_path / "nika.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert (row["level"], row["message"]) == ("WARNING", "probe failed")
    assert row["exception"].startswith("Traceback")
    assert row["exception"].endswith("ValueError: bad reply")


def test_a_closed_session_gets_no_events_from_unbound_threads(tmp_path: Path) -> None:
    import threading

    def log_from_helper(message: str) -> None:
        helper = threading.Thread(target=log_event, args=("probe", message))
        helper.start()
        helper.join()

    bind_session_dir(tmp_path)
    log_from_helper("while open")
    release_session_dir(tmp_path)
    log_from_helper("after close")
    log_event("summary", "from the session's own context")
    rows = (tmp_path / "nika.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(row)["message"] for row in rows] == [
        "while open",
        "from the session's own context",
    ]
