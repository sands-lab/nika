"""Lightweight artifact rechecks logged during a benchmark trial."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from nika.benchmark_engine import use_engine
from nika.benchmark_engine.client import EngineClient
from nika.benchmark_engine.engine import BenchmarkEngine
from nika.benchmark_engine.protocol import FaultCheck, TrialHandle
from nika.evaluator.validity import detect_trial_validity
from nika.execution import presence
from nika.execution.presence import (
    PresenceWatch,
    bind_injected_failure,
    clear_injected_failure,
    record_injection_verify,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def injected(monkeypatch):
    """Bind two independent sessions and skip the retry delay on failed reads."""
    monkeypatch.setattr(presence, "time", Mock())
    fault = Mock(root_cause_name="bgp_asn_misconfig", dynamic_artifact=False)
    other = Mock(root_cause_name="bgp_asn_misconfig")
    bind_injected_failure("s-local", fault, {"host": "r1"})
    bind_injected_failure("s-other", other, None)
    try:
        yield fault
        other.recheck_artifact.assert_not_called()
    finally:
        clear_injected_failure("s-local")
        clear_injected_failure("s-other")


def _engine_watch(
    session_id: str, trial_dir: Path, *, delay_sec: float = 30
) -> PresenceWatch:
    """The watch the engine starts when the agent may begin."""
    engine = BenchmarkEngine()
    handle = TrialHandle(session_id=session_id, trial_dir=str(trial_dir))
    return PresenceWatch(
        session_id,
        trial_dir,
        delay_sec=delay_sec,
        check=lambda: engine._fault_check(handle),
    )


@pytest.fixture
def logged(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    checks: list[dict] = []
    monkeypatch.setattr(presence, "log_presence_check", checks.append)
    monkeypatch.setattr(presence, "bind_session_dir", lambda _path: None)
    return checks


def test_fast_agent_reads_only_the_injected_instance_before_cleanup(
    tmp_path, logged, injected
):
    injected.recheck_artifact.return_value = {
        "present": True,
        "evidence": {"wrong_asn": 65000},
    }
    record_injection_verify(
        fault="bgp_asn_misconfig",
        verify_result={"verified": True, "details": {"running_asn": 65000}},
    )
    (tmp_path / "ground_truth.json").write_text('{"is_anomaly":true}')
    watch = _engine_watch("s-local", tmp_path)
    watch.start()
    watch.finish()
    assert [item["phase"] for item in logged] == ["post_inject", "before_cleanup"]
    assert logged[0]["check"] == "verify_fault"
    assert logged[-1]["result"] == "present"
    assert logged[-1]["evidence"]["wrong_asn"] == 65000
    injected.recheck_artifact.assert_called_once_with({"host": "r1"})


def test_absent_artifact_is_only_logged(tmp_path, logged, injected):
    injected.recheck_artifact.return_value = {
        "present": False,
        "error": "fault artifact absent",
    }
    (tmp_path / "ground_truth.json").write_text('{"is_anomaly":true}')
    watch = _engine_watch("s-local", tmp_path)
    watch.start()
    assert watch.finish() is None
    assert injected.recheck_artifact.call_count == 2
    assert [item["result"] for item in logged] == ["absent"]
    assert logged[0]["error"] == "fault artifact absent"


def test_remote_artifact_is_checked_during_and_before_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, logged: list[dict]
) -> None:
    from nika.remote.client import RemoteClient

    (tmp_path / "ground_truth.json").write_text(
        json.dumps({"is_anomaly": True}), encoding="utf-8"
    )
    from nika.benchmark_engine import engine as engine_module

    monkeypatch.setattr(engine_module, "remote_lab", lambda: True)
    calls: list[str] = []

    def remote_check(_self: RemoteClient, session_id: str) -> dict:
        calls.append(session_id)
        return {
            "present": len(calls) == 1,
            "fault": "bgp_asn_misconfig",
            "evidence": {},
            "error": None if len(calls) == 1 else "fault artifact absent",
        }

    monkeypatch.setattr(RemoteClient, "fault_artifact", remote_check)
    watch = _engine_watch("s-remote", tmp_path, delay_sec=0)
    watch.start()
    watch._thread.join(timeout=5)
    watch.finish()
    # The engine's timeline logs the post-inject read, not the watch.
    assert len(calls) == 2
    assert [item["phase"] for item in logged] == ["during_agent", "before_cleanup"]
    assert logged[-1]["result"] == "absent"


@pytest.mark.parametrize(
    ("result", "phases", "details"),
    [
        ("error", ["during_agent", "before_cleanup"], {"fault_presence": "unverified"}),
        (
            "absent",
            ["during_agent", "before_cleanup"],
            {"absent_faults": ["link_down"]},
        ),
    ],
)
def test_engine_fault_checks_preserve_unverified_and_absent_reads(
    tmp_path: Path,
    logged: list[dict],
    monkeypatch: pytest.MonkeyPatch,
    result: str,
    phases: list[str],
    details: dict,
) -> None:
    engine = EngineClient("http://test", token="test")
    calls = []

    def read_fault(handle):
        calls.append(handle)
        return FaultCheck(result=result, fault="link_down")

    monkeypatch.setattr(engine, "fault_check", read_fault)
    with use_engine(engine):
        watch = PresenceWatch("s-remote-engine", tmp_path, delay_sec=0)
        watch.start()
        watch._thread.join(timeout=5)
        watch.finish()
    assert (
        calls
        == [TrialHandle(session_id="s-remote-engine", trial_dir=str(tmp_path))] * 2
    )
    assert [item["phase"] for item in logged] == phases

    (tmp_path / "ground_truth.json").write_text(json.dumps({"is_anomaly": True}))
    (tmp_path / "nika.jsonl").write_text(
        "".join(
            json.dumps({"event": "fault_presence_recheck", "data": item}) + "\n"
            for item in logged
        )
    )
    assert detect_trial_validity(tmp_path).details == details


class _Timeline:
    """Records when the engine recovers the timeline's failures."""

    def __init__(self, order: list[str]) -> None:
        self.order = order

    def close(self) -> None:
        self.order.append("recover")


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("finished", ["before_cleanup", "recover", "teardown"]),
        ("aborted", ["recover", "teardown"]),
    ],
)
def test_stop_trial_reads_presence_before_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str, expected: list[str]
) -> None:
    order: list[str] = []
    engine = BenchmarkEngine()
    handle = TrialHandle(session_id="s-stop", trial_dir=str(tmp_path))
    monkeypatch.setattr(presence, "DURING_AGENT_DELAY_SEC", 30.0)
    monkeypatch.setattr(presence, "bind_session_dir", lambda _path: None)
    monkeypatch.setattr(
        presence, "log_presence_check", lambda record: order.append(record["phase"])
    )
    monkeypatch.setattr(
        engine,
        "_fault_check",
        lambda _handle: FaultCheck(result="present", fault="link_down"),
    )
    monkeypatch.setattr(
        engine, "_stop_trial", lambda _handle, status: order.append("teardown")
    )
    engine._schedulers[handle.session_id] = _Timeline(order)
    engine._watch_presence(handle)
    engine.stop_trial(handle, status=status)
    assert order == expected


def test_recheck_retries_once_on_exception(injected):
    injected.recheck_artifact.side_effect = [
        RuntimeError("Timed out running `ip -j route` on r1"),
        {"present": True, "evidence": {"wrong_asn": 65000}},
    ]
    result = presence.recheck_bound_artifact("s-local")
    assert result["present"] is True
    assert result["evidence"]["wrong_asn"] == 65000
    assert injected.recheck_artifact.call_count == 2
    assert result["error"] is None


def test_presence_finish_bounds_blocked_during_check_and_suppresses_late_publish(
    tmp_path: Path, logged: list[dict]
) -> None:
    """P1.15c: blocked during_agent check times out finish() as error and never publishes late."""
    import threading

    entered = threading.Event()
    release = threading.Event()

    def blocked_check() -> FaultCheck:
        entered.set()
        release.wait(timeout=5.0)
        return FaultCheck(result="present", fault="link_down")

    watch = PresenceWatch("s-blocked", tmp_path, delay_sec=0.0, check=blocked_check)
    watch.start()
    assert entered.wait(timeout=2.0)

    watch.finish(timeout_sec=0.1)
    assert len(logged) == 1
    assert logged[0]["phase"] == "before_cleanup"
    assert logged[0]["result"] == "error"
    assert "Timed out" in str(logged[0]["error"])

    # Unblocking the wedged during_agent thread must NOT publish late evidence.
    release.set()
    assert watch._thread is not None
    watch._thread.join(timeout=2.0)
    assert len(logged) == 1


def test_presence_cancel_and_replacement_suppress_late_publication(
    tmp_path: Path, logged: list[dict]
) -> None:
    """P1.15c: cancel() or replacement run.json suppresses late publication."""
    import threading

    # 1. Cancel while check is in flight suppresses publication.
    entered = threading.Event()
    release = threading.Event()

    def in_flight_check() -> FaultCheck:
        entered.set()
        release.wait(timeout=5.0)
        return FaultCheck(result="present", fault="link_down")

    watch = PresenceWatch("s-cancel", tmp_path, delay_sec=0.0, check=in_flight_check)
    watch.start()
    assert entered.wait(timeout=2.0)
    watch.cancel()
    release.set()
    assert watch._thread is not None
    watch._thread.join(timeout=2.0)
    assert logged == []

    # 2. Replacing run.json before check finishes prevents writing to the new attempt.
    run_path = tmp_path / "run.json"
    run_path.write_text(
        json.dumps(
            {
                "session_id": "s-slot",
                "agent_session_id": "agent-old",
                "created_at": "2026-01-01T00:00:00",
            }
        ),
        encoding="utf-8",
    )
    entered2 = threading.Event()
    release2 = threading.Event()

    def slow_check() -> FaultCheck:
        entered2.set()
        release2.wait(timeout=5.0)
        return FaultCheck(result="present", fault="link_down")

    watch2 = PresenceWatch("s-slot", tmp_path, delay_sec=0.0, check=slow_check)
    watch2.start()
    assert entered2.wait(timeout=2.0)
    run_path.write_text(
        json.dumps(
            {
                "session_id": "s-slot",
                "agent_session_id": "agent-new",
                "created_at": "2026-01-01T00:05:00",
            }
        ),
        encoding="utf-8",
    )
    release2.set()
    assert watch2._thread is not None
    watch2._thread.join(timeout=2.0)
    assert logged == []


def test_presence_finish_bounds_blocked_before_cleanup_check(
    tmp_path: Path, logged: list[dict]
) -> None:
    """P1.15c: a blocked before_cleanup check times out cleanly as error."""
    import threading

    release = threading.Event()

    def stuck_final() -> FaultCheck:
        release.wait(timeout=5.0)
        return FaultCheck(result="present", fault="link_down")

    watch = PresenceWatch("s-stuck-final", tmp_path, delay_sec=30.0, check=stuck_final)
    watch.start()
    watch.finish(timeout_sec=0.1)
    release.set()
    assert len(logged) == 1
    assert logged[0]["phase"] == "before_cleanup"
    assert logged[0]["result"] == "error"
    assert "Timed out" in str(logged[0]["error"])


def test_finish_preserves_in_flight_during_agent_publication_order(
    tmp_path: Path, logged: list[dict]
) -> None:
    """An in-flight during_agent check that finishes before timeout publishes before before_cleanup."""
    import threading
    import time

    entered = threading.Event()
    release = threading.Event()
    calls = 0

    def check() -> FaultCheck:
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            assert release.wait(timeout=2.0)
        return FaultCheck(result="present", fault="link_down")

    watch = PresenceWatch("s-order", tmp_path, delay_sec=0.0, check=check)
    original_publish = watch._publish

    def slow_during_publish(record: dict, *, deadline: float | None = None) -> None:
        if record["phase"] == "during_agent":
            time.sleep(0.05)
        original_publish(record, deadline=deadline)

    watch._publish = slow_during_publish  # type: ignore[method-assign]
    watch.start()
    assert entered.wait(timeout=2.0)

    finisher = threading.Thread(target=watch.finish, kwargs={"timeout_sec": 2.0})
    finisher.start()
    assert watch._stop.wait(timeout=2.0)
    release.set()
    finisher.join(timeout=2.0)
    assert not finisher.is_alive()
    assert watch._thread is not None
    watch._thread.join(timeout=2.0)
    assert [item["phase"] for item in logged] == ["during_agent", "before_cleanup"]
