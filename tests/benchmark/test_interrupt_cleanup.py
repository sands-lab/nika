"""Ctrl+C during benchmark must undeploy labs and not count as agent_failed."""

from __future__ import annotations

import json
import signal
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest

from nika.benchmark_engine.protocol import AgentTask
from nika.workflows.benchmark import attempt, trial_execution, worker_pool
from nika.workflows.benchmark.run import (
    cleanup_benchmark_interrupt,
)
from nika.workflows.benchmark.trial_execution import run_single_case
from tests.benchmark.trial_helpers import batch_trial, run_batch

pytestmark = pytest.mark.unit


def test_cleanup_stops_only_owned_trials_and_clears_stale_job_index(tmp_path):
    root = tmp_path / "job"
    slots = root / "trials"
    foreign = tmp_path / "other" / "trials" / "same"
    for path in (slots / "active", slots / "same", slots / "orphan", foreign):
        path.mkdir(parents=True)
    (root / "run.json").write_text('{"run_id":"x","agent_type":"cli.claude"}')
    running = [
        {"session_id": "job", "session_dir": str(root)},
        {"session_id": "active", "session_dir": str(slots / "active")},
        {"session_id": "orphan", "session_dir": None},
        {"session_id": "same", "session_dir": str(foreign)},
        {"session_id": "../other", "session_dir": None},
    ]
    with (
        patch.object(worker_pool, "SessionStore") as store,
        patch.object(worker_pool, "benchmark_engine") as engine,
        patch("nika.execution.session_close.close_session") as close,
        patch.object(trial_execution, "mark_session_aborted") as mark,
    ):
        store.return_value.list_running_sessions.return_value = running
        store.return_value.get_session.side_effect = FileNotFoundError
        assert cleanup_benchmark_interrupt(root) == 3
    close.assert_called_once_with(session_id="job", undeploy=False, session_dir=root)
    stops = engine.return_value.stop_trial.call_args_list
    assert len(stops) == 2
    assert {c.args[0].session_id for c in stops} == {"active", "orphan"}
    for c in stops:
        assert c.args[0].trial_path == slots / c.args[0].session_id
        assert c.kwargs == {"status": "aborted"}
    assert sorted(c.args[0] for c in mark.call_args_list) == [
        slots / "active",
        slots / "orphan",
    ]


def test_cleanup_keeps_unselected_counted_linked_and_malformed_slots(tmp_path):
    slots = tmp_path / "trials"
    foreign = tmp_path / "other"
    foreign.mkdir()
    original = b'{"status":"running"}'
    (foreign / "run.json").write_bytes(original)
    contents = {
        "not_started": original,
        "reused": b'{"session_id":"reused","status":"running","agent_session_id":"old"}',
        "mismatch": b'{"session_id":"other","status":"running"}',
        "bad": b"\xff",
        "counted": b'{"outcome":"agent_failed","status":"finished"}',
        "finishing": original,
        "finished": b'{"status":"finished","session_id":"finished__rec","end_time":"2026-09-26T14:16:58"}',
    }
    for name, data in contents.items():
        (slots / name).mkdir(parents=True)
        (slots / name / "run.json").write_bytes(data)
    (slots / "finished" / "nika.jsonl").write_text(
        '{"event":"env_preload_failed","level":"ERROR","message":"preload boom"}\n'
    )
    (slots / "linked").symlink_to(foreign)
    (slots / "record").mkdir()
    (slots / "record" / "run.json").symlink_to(foreign / "run.json")
    store = worker_pool.SessionStore(tmp_path / "sessions", tmp_path / "sessions.db")
    store.create_session({"session_id": "job", "session_dir": str(tmp_path)})
    for sid in (*contents, "linked", "record"):
        if sid != "finished":
            store.create_session(
                {
                    "session_id": sid,
                    "session_dir": str(slots / sid),
                    "agent_session_id": "new",
                }
            )
    slot_lease = worker_pool.slot_lease

    def finish_before_lease(slot, *, worker=False):
        if slot.name == "finishing" and not worker:
            (slot / "run.json").write_bytes(contents["counted"])
        return slot_lease(slot, worker=worker)

    with (
        patch.object(worker_pool, "slot_lease", finish_before_lease),
        patch.object(worker_pool, "SessionStore", return_value=store),
        patch.object(worker_pool, "benchmark_engine") as engine,
        patch("nika.execution.session_close.close_session") as close,
    ):
        assert (
            cleanup_benchmark_interrupt(
                tmp_path,
                trial_ids=(set(contents) | {"record", "linked"}) - {"not_started"},
            )
            == 1
        )
        close.assert_not_called()
        engine.assert_not_called()
    for name, data in contents.items():
        path = slots / name / "run.json"
        if name == "finished":
            meta = json.loads(path.read_text())
            assert meta["status"] == meta["outcome"] == "aborted"
        elif name == "finishing":
            assert path.read_bytes() == contents["counted"]
        else:
            assert path.read_bytes() == data
    assert (foreign / "run.json").read_bytes() == original
    assert (slots / "record" / "run.json").is_symlink()


@pytest.mark.parametrize("retry", [False, True], ids=["single", "serial-retry"])
def test_run_single_case_interrupt_closes_and_reraises(tmp_path: Path, retry) -> None:
    session_dir = tmp_path / "trials" / "dc_clos__x__t01"
    session_dir.mkdir(parents=True)
    (session_dir / "ground_truth.json").write_text("{}", encoding="utf-8")
    session_id = "dc_clos__x__t01"
    row = {
        "failure": "link_down",
        "scenario": "dc_clos",
        "topo_size": "m",
        "inject": {"host_name": "client_0"},
    }

    with (
        patch.object(worker_pool, "firecracker_enabled", return_value=False),
        patch.object(trial_execution, "firecracker_enabled", return_value=False),
        patch(
            "nika.benchmark_engine.engine.start_net_env",
            return_value=session_id,
        ),
        patch(
            "nika.benchmark_engine.engine.BenchmarkEngine.begin",
            return_value=AgentTask(task_description="Diagnose the network."),
        ),
        patch(
            "nika.workflows.benchmark.trial_execution.start_agent",
            side_effect=KeyboardInterrupt(),
        ),
        patch("nika.workflows.benchmark.trial_execution.Session") as session_cls,
        patch("nika.benchmark_engine.engine.Session") as engine_session_cls,
        patch("nika.benchmark_engine.engine.close_session") as close_mock,
        patch(
            "nika.workflows.benchmark.trial_execution._finish_batch_trial"
        ) as finalize_mock,
        patch(
            "nika.workflows.benchmark.trial_execution.scenario_requires_topo_size",
            return_value=True,
        ),
    ):
        session_cls.return_value.load_running_session.return_value = MagicMock()
        engine_session_cls.return_value.load_running_session.return_value = MagicMock(
            task_description="Diagnose the network.",
            **{"resolve_agent_session_id.return_value": "20260101-120000-a-c0ffee"},
        )
        with pytest.raises(KeyboardInterrupt):
            if retry:
                close_mock.side_effect = [OSError("transient close failure"), None]
                run_batch(tmp_path, trials=[replace(batch_trial(), row=row)], workers=1)
            else:
                run_single_case(
                    row=row,
                    agent_type="byo.langgraph",
                    llm_provider="openai",
                    model="gpt-5-mini",
                    max_steps=5,
                    result_dir=str(tmp_path),
                    trial_id=session_id,
                    trial_index=1,
                    case_key="dc_clos__x",
                )

    expected = call(
        session_id=session_id,
        undeploy=True,
        session_dir=session_dir,
        status="aborted",
    )
    assert close_mock.call_args_list == [expected] * (2 if retry else 1)
    saved = json.loads((session_dir / "run.json").read_text())
    assert saved["status"] == saved["outcome"] == "aborted"
    finalize_mock.assert_not_called()


@pytest.mark.parametrize(
    "when",
    [
        "before_start",
        "during_start",
        "interrupt_before_pid",
        "during_join",
        "join_failure",
        "sigint",
        "sigint_close_failure",
    ],
)
def test_cancel_worker_without_timeout(tmp_path, when, request):
    """A worker missing from the cleanup snapshot must never wait indefinitely."""
    batch = worker_pool.TrialWorkers()
    trial = batch_trial()
    slot = tmp_path / "trials" / trial.trial_id
    sid = attempt.store_session_id_for_trial(trial.trial_id, tmp_path)
    store = worker_pool.SessionStore(tmp_path / "sessions", tmp_path / "sessions.db")

    def cancel():
        batch.stop(signal_first=True)

    proc = MagicMock()
    proc.pid = None
    proc.is_alive.side_effect = lambda: not proc.terminate.called

    def create(*, target, kwargs):
        if when == "before_start":
            cancel()

        def register():
            store.create_session(
                {
                    "session_id": sid,
                    "agent_session_id": "mine",
                    "session_dir": str(slot),
                    "launcher_nonce": kwargs["vm_generation"],
                }
            )
            if when == "during_start":
                cancel()
            if when == "interrupt_before_pid":
                handler = signal.getsignal(signal.SIGINT)
                assert callable(handler)
                handler(signal.SIGINT, None)
            proc.pid = 42

        proc.start.side_effect = register
        return proc

    def join(timeout):
        if when.startswith("sigint") and timeout is None:
            proc.is_alive.side_effect = None
            proc.is_alive.return_value = False
            raise KeyboardInterrupt
        if when == "join_failure" and timeout is None:
            raise OSError("join failed")
        if when == "during_join" and timeout is None:
            cancel()
        assert proc.terminate.called

    def close_registration(**kwargs):
        assert not proc.is_alive()
        release.assert_called_once()
        assert kwargs["expected_agent_session_id"] == "mine"
        assert kwargs["expected_session_dir"] == slot
        store.delete_session(kwargs["session_id"])
        if when == "sigint_close_failure":
            raise OSError("failed to finish closing registration")

    proc.join.side_effect = join
    if when == "interrupt_before_pid":
        # A background test runner can inherit SIG_IGN from its shell.
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        request.addfinalizer(lambda: signal.signal(signal.SIGINT, previous))
    original_handler = signal.getsignal(signal.SIGINT)
    with (
        patch("multiprocessing.get_context") as ctx,
        patch.object(worker_pool, "SessionStore", return_value=store),
        patch(
            "nika.execution.session_close.close_session", side_effect=close_registration
        ) as close,
        patch.object(worker_pool, "firecracker_enabled", return_value=True),
        patch.object(worker_pool, "release_trial") as release,
        patch.object(trial_execution, "finalize_timed_out_trial") as finalize,
        pytest.raises(
            OSError if when == "join_failure" else KeyboardInterrupt
        ) as caught,
    ):
        ctx.return_value.RawValue.return_value = SimpleNamespace(
            value=attempt.WorkerState.ACTIVE
        )
        ctx.return_value.Process.side_effect = create
        worker_pool.run_trial_with_timeout(
            trial,
            isolate=True,
            workers=batch,
            case_timeout=0,
            result_dir=str(tmp_path),
            agent_type="mock",
            llm_provider=None,
            model=None,
            max_steps=None,
            session_tag=None,
            release_meta=None,
        )
    assert signal.getsignal(signal.SIGINT) is original_handler
    finalize.assert_not_called()
    if when == "before_start":
        proc.start.assert_not_called()
        close.assert_not_called()
    else:
        assert proc.terminate.call_count == int(not when.startswith("sigint"))
        if when == "sigint_close_failure":
            assert any(
                "failed to finish closing registration" in note
                for note in caught.value.__notes__
            )
        release.assert_called_once()
        close.assert_called_once()
    assert not store.list_running_sessions()
    assert not (tmp_path / "worker-crashes").exists()


@pytest.mark.parametrize("error", [KeyboardInterrupt(), RuntimeError("boom")])
def test_abort_stops_only_its_own_batch_without_waiting_for_blocked_threads(
    tmp_path, error
):
    from concurrent.futures import ThreadPoolExecutor

    ready = threading.Barrier(4)
    release = threading.Event()
    stopped = []
    peer_done = threading.Event()
    signals = []
    proc = MagicMock()
    proc.is_alive.side_effect = lambda: not proc.join.called
    proc.join.side_effect = lambda timeout: signals.append(proc.terminate.called)

    def execute(trial, *, workers, result_dir, **kwargs):
        if Path(result_dir).name == "aborted" and trial.trial_index == 2:
            with workers.lock:
                workers.active.add(proc)
        ready.wait(timeout=5)
        if Path(result_dir) == tmp_path / "aborted" and trial.trial_index == 1:
            raise error
        assert release.wait(5)
        stopped.append((Path(result_dir).name, workers.cancelled))
        if Path(result_dir).name == "aborted":
            peer_done.set()

    with (
        patch.object(worker_pool, "run_trial_with_timeout", side_effect=execute),
        patch.object(worker_pool, "cleanup_benchmark_interrupt") as cleanup,
        ThreadPoolExecutor(2) as executor,
    ):
        other = executor.submit(run_batch, tmp_path / "other")
        aborted = executor.submit(run_batch, tmp_path / "aborted")
        try:
            with pytest.raises(type(error)):
                aborted.result(timeout=4)
            cleanup.assert_called_once_with(
                tmp_path / "aborted", trial_ids={"dc_clos__x__t01", "dc_clos__x__t02"}
            )
            assert not other.done()
        finally:
            release.set()
        assert other.result(timeout=5) == []
    assert peer_done.wait(5)
    assert signals == [isinstance(error, RuntimeError)]
    assert sorted(stopped) == [("aborted", True), ("other", False), ("other", False)]


def test_run_trials_batch_sliding_window_refills_slot(tmp_path):
    """Trial 3 can only release trial 1 if it starts before the first wave ends."""
    third = threading.Event()

    def execute(trial, **kwargs):
        if trial.trial_index == 1:
            assert third.wait(5)
        elif trial.trial_index == 3:
            third.set()

    with patch.object(worker_pool, "run_trial_with_timeout", side_effect=execute):
        assert run_batch(tmp_path, 3) == []
    assert third.is_set()
