"""Offline interleavings across deployment, recovery and publication."""

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from nika.benchmark_engine import engine, server
from nika.engine_protocol import EngineError, TrialHandle, TrialRequest
from nika.execution.session_close import close_session
from nika.utils.session import Session
from nika.utils.session_resolve import TrialAbsent
from nika.utils.session_store import SessionStore
from nika.workflows.benchmark import (
    attempt,
    resume,
    trial_execution,
    trial_record,
    worker_pool,
)
from nika.workflows.eval.session import TrialChanged, score_trial

pytestmark = pytest.mark.unit


@pytest.fixture
def slot(tmp_path, monkeypatch):
    monkeypatch.setenv("NIKA_STATE_DIR", str(tmp_path / "state"))
    path = tmp_path / "trials" / "case"
    path.mkdir(parents=True)
    return path


def owner(slot, agent="b"):
    return dict(
        session_id="case",
        agent_session_id=agent,
        created_at=agent,
        session_dir=str(slot),
        status="finished",
        end_time="done",
    )


def handle(slot, agent="a"):
    return TrialHandle(session_id="case", trial_dir=str(slot), agent_session_id=agent)


def test_scan_before_registration_and_launcher_lease(slot):
    store = SessionStore()
    current = owner(slot)
    store.create_session(current)
    with patch.object(resume, "close_session") as close:
        assert not resume.cleanup_benchmark_session("case", slot, expected_record={})
        close.assert_not_called()
    store.delete_session("case")
    with attempt.slot_lease(slot):
        assert not resume.cleanup_benchmark_session("case", slot, expected_record={})
    assert resume.cleanup_benchmark_session("case", slot, expected_record={})


@pytest.mark.parametrize("phase", ["deploying", "deployed", "ready"])
def test_fifo_rejects_stale_handle_before_queue(slot, phase):
    trials = server._Trials(Mock())
    trial = server._Trial("case", phase)
    trials._trials["case"] = trial
    if phase != "deploying":
        trial.handle = handle(slot, "b")
    for call in (trials.stop, trials.begin):
        with pytest.raises(EngineError):
            call({"handle": handle(slot).model_dump()})
    assert not trial.queue and not trial.running


def test_owner_rejects_stale_handle_before_any_side_effect(slot):
    SessionStore().create_session(owner(slot))
    runtime = engine.BenchmarkEngine()
    scheduler = runtime._schedulers["case"] = Mock()
    with pytest.raises(EngineError):
        runtime.stop_trial(handle(slot))
    scheduler.close.assert_not_called()
    with patch("nika.execution.session_close._stop_session_record") as stop:
        with pytest.raises(ValueError):
            close_session("case", expected_agent_session_id="a")
        stop.assert_not_called()


def test_registration_loser_does_not_rollback_winner(slot):
    runtime = engine.BenchmarkEngine()

    def lose(*args):
        from contextvars import Context

        Context().run(SessionStore().create_session, owner(slot))
        raise RuntimeError("lost")

    req = TrialRequest(
        session_id="case",
        trial_dir=str(slot),
        task={"scenario": "simple_bgp", "failure": "link_down"},
    )
    with (
        patch.object(runtime, "_deploy", lose),
        patch.object(engine, "close_session") as close,
        patch(
            "nika.benchmark_engine.tasks.resolve_trial",
            return_value=SimpleNamespace(task=req.task),
        ),
        patch("nika.schedule.schedule_for_task"),
    ):
        with pytest.raises(RuntimeError, match="lost"):
            runtime.start_trial(req)
        close.assert_not_called()


def test_worker_claim_excludes_unclaimed_released_and_changed(slot):
    batch = worker_pool.TrialWorkers()
    for name, state in [
        ("lost", attempt.WorkerState.OWNERSHIP_LOST),
        ("done", attempt.WorkerState.COMPLETED),
        ("never", attempt.WorkerState.ACTIVE),
        ("case", attempt.WorkerState.ACTIVE),
    ]:
        batch.started[name] = SimpleNamespace(value=state)
        batch.claims[name] = SimpleNamespace(value=b"")
        if name != "never":
            attempt.publish_claim(batch.claims[name], owner(slot, "a"))
    assert batch.cleanup_slots() == {"case"}
    before = owner(slot)
    (slot / "run.json").write_text(json.dumps(before))
    token = attempt.claim.set(batch.claims["case"])
    try:
        with pytest.raises(TrialChanged):
            attempt.verify_claim(slot, attempt.claimed(batch.claims["case"]))
        worker_pool.record_worker_crash(
            slot.parent.parent, slot, exit_code=-9, last_error=None
        )
        from nika.utils.session_artifacts import seal_traces

        seal_traces(slot, expected=attempt.claimed(batch.claims["case"]))
    finally:
        attempt.claim.reset(token)
    assert json.loads((slot / "run.json").read_text()) == before


def test_closed_replacement_survives_delayed_clear_and_grade(slot):
    before = owner(slot)
    (slot / "run.json").write_text(json.dumps(before))
    old = Session()
    old._apply_session_meta(owner(slot, "a"))
    old.store.index_closed_run("case", before)
    with pytest.raises(ValueError):
        old.clear_session(status="error")
    row = old.store.index.get_row("case")
    assert row and row["status"] == "finished"
    scorer = Mock()
    with pytest.raises(TrialChanged):
        score_trial(scorer, handle(slot), expected_record=owner(slot, "a"))
    scorer.score.assert_not_called()
    assert json.loads((slot / "run.json").read_text()) == before


def test_close_during_agent_ready_revokes_watch(slot):
    runtime = engine.BenchmarkEngine()
    scheduler = runtime._schedulers["case"] = Mock(plan=None)
    scheduler.wait_agent_start.side_effect = lambda: runtime.stop_trial(
        handle(slot), status="aborted"
    )
    with patch.object(runtime, "_stop_trial"), pytest.raises(EngineError):
        runtime.schedule_operation(handle(slot), "agent-ready")
    assert not runtime._presence and not runtime._schedulers


@pytest.mark.parametrize("error", [TrialAbsent, FileNotFoundError])
def test_only_typed_absence_stamps_trial(slot, error):
    data = dict(owner(slot, "a"), engine={}, status="running")
    (slot / "run.json").write_text(json.dumps(data))
    backend = Mock()
    backend.stop_trial.side_effect = error("missing")
    with pytest.raises(error):
        trial_record.stop_trial(backend, handle(slot))
    assert json.loads((slot / "run.json").read_text())["status"] == (
        "finished" if error is TrialAbsent else "running"
    )


@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize("timeout", [False, True])
def test_unconfirmed_stop_preserves_ready_attempt(slot, registered, timeout):
    from tests.benchmark.trial_helpers import batch_trial

    trial = batch_trial(case_key="case")
    root = slot.parent.parent
    slot = trial_execution.trial_dir(root, trial.case_key, trial.trial_index)
    slot.mkdir()
    sid = attempt.store_session_id_for_trial(trial.trial_id, root)
    active = TrialHandle(session_id=sid, trial_dir=str(slot), agent_session_id="a")
    if registered:
        SessionStore().create_session(
            dict(owner(slot, "a"), session_id=sid, status="running")
        )
    backend = Mock()
    backend.start_trial.return_value = active
    backend.begin.return_value = SimpleNamespace(
        task_description="test", scheduled=False
    )
    backend.stop_trial.side_effect = OSError("stop unresolved")
    submission = slot / "submission.json"
    submission.write_text('{"answer": 42}')
    shared = SimpleNamespace(value=b"")
    token = attempt.claim.set(shared)
    try:
        with (
            patch.object(trial_execution, "benchmark_engine", return_value=backend),
            patch.object(trial_execution, "engine_record", return_value={}),
            patch.object(
                trial_execution,
                "start_agent",
                side_effect=lambda **kw: kw["trial_record"].end_session(),
            ),
            patch.object(trial_execution, "score_trial") as grade,
            pytest.raises(OSError, match="stop unresolved"),
        ):
            if timeout:
                trial_record._write_record(
                    active, {}, engine={}, ready=True, status="running"
                )
                trial_execution.finalize_timed_out_trial(
                    trial,
                    result_dir=str(root),
                    error=TimeoutError(),
                    expected_claim=attempt.claimed(shared),
                )
            else:
                trial_execution._run_engine_trial(
                    {"task": {"scenario": "simple_bgp", "failure": "link_down"}},
                    facts={},
                    scheduled=False,
                    summary="case",
                    agent_type="mock",
                    llm_provider=None,
                    model=None,
                    max_steps=None,
                    result_dir=str(root),
                    session_tag=None,
                    release_meta=None,
                    trial_id=trial.trial_id,
                    trial_index=trial.trial_index,
                    case_key=trial.case_key,
                )
    finally:
        attempt.claim.reset(token)
    grade.assert_not_called()
    saved = attempt.verify_claim(slot, attempt.claimed(shared))
    assert saved["ready"] and saved["status"] == "running"
    assert not {"outcome", "score_status", "end_time"} & saved.keys()
    assert submission.read_text() == '{"answer": 42}'
    assert not (slot / "eval_metrics.json").exists()


def test_remote_agent_completion_does_not_authorize_offline_grading(slot, monkeypatch):
    from nika.workflows.eval import session as evaluation

    active = handle(slot)
    record = trial_record.TrialRecord.create(active, engine={}, facts={})
    record.update_session(ready=True)
    (slot / "submission.json").write_text('{"answer": 42}')
    record.end_session()
    assert record.agent_end_time and not hasattr(record, "end_time")
    # Reproduce the timestamp written by older frontends on agent return.
    Session.end_session(record)
    backend = Mock()
    backend.stop_trial.side_effect = OSError("stop unresolved")
    with pytest.raises(OSError, match="stop unresolved"):
        trial_record.stop_trial(backend, active)
    assert not SessionStore().is_running("case")
    before = json.loads((slot / "run.json").read_text())
    monkeypatch.setattr(worker_pool, "benchmark_engine", lambda: backend)
    token = attempt.cleanup_claims.set({"case": attempt.identity(before)})
    try:
        assert worker_pool.cleanup_benchmark_interrupt(slot.parent.parent) == 0
        assert backend.stop_trial.call_count == 2
    finally:
        attempt.cleanup_claims.reset(token)
    assert before["status"] == "running" and before["end_time"]
    with patch.object(evaluation, "trial_scorer") as scorer:
        with pytest.raises(FileNotFoundError, match="No closed session"):
            evaluation.run_eval_metrics(result_dir=slot.parent.parent)
        with pytest.raises(ValueError, match="not closed"):
            evaluation.run_eval_metrics(session_id="case", session_dir=slot)
        with pytest.raises(ValueError, match="not closed"):
            score_trial(backend, active)
        scorer.assert_not_called()
    backend.score.assert_not_called()
    assert not (slot / "eval_metrics.json").exists()
    assert json.loads((slot / "run.json").read_text()) == before


@pytest.mark.parametrize("mode", ["release_failure", "released", "sigterm_abort"])
def test_parent_timeout_requires_confirmed_teardown(slot, mode):
    from nika.firecracker.vmm import VmmError
    from nika.workflows.benchmark import engine_lifecycle
    from tests.benchmark.trial_helpers import batch_trial

    trial = batch_trial(case_key="case")
    root = slot.parent.parent
    slot = root / "trials" / trial.trial_id
    slot.mkdir()
    sid = attempt.store_session_id_for_trial(trial.trial_id, root)
    active = handle(slot).model_copy(update={"session_id": sid})
    record = trial_record._write_record(
        active, {}, engine={}, ready=True, status="running"
    )
    submission = slot / "submission.json"
    submission.write_text('{"answer": 42}')
    shared = SimpleNamespace(value=b"")
    attempt.publish_claim(shared, record)
    backend = Mock()
    proc = Mock(pid=42, exitcode=-15)
    proc.is_alive.side_effect = lambda: not proc.terminate.called
    vm = mode != "sigterm_abort"

    def abort():
        trial_record.stop_trial(backend, active, status="aborted")
        trial_record.mark_session_aborted(slot, **attempt.identity(record))

    if not vm:
        proc.terminate.side_effect = abort
        backend.stop_trial.side_effect = [None, TrialAbsent("already stopped")]

    def release(key, *, generation):
        assert (
            key == sid
            and generation
            == ctx.return_value.Process.call_args.kwargs["kwargs"]["vm_generation"]
        )
        assert attempt.verify_claim(slot, attempt.claimed(shared)) == record
        grade.assert_not_called()
        if mode == "release_failure":
            raise VmmError("uncertain disposal")
        return True

    release_vm = Mock(side_effect=release)
    with (
        patch("multiprocessing.get_context") as ctx,
        patch.object(trial_execution, "benchmark_engine", return_value=backend),
        patch.object(trial_execution, "firecracker_enabled", return_value=vm),
        patch.object(worker_pool, "firecracker_enabled", return_value=vm),
        patch.object(worker_pool, "release_trial", release_vm),
        patch.object(trial_execution, "active_trial_lab", return_value=None),
        patch.object(
            engine_lifecycle, "recorded_engine", return_value={"firecracker": True}
        ),
        patch("nika.firecracker.trial.trial_dir", return_value=root / "vm"),
        patch.object(trial_execution, "score_trial") as grade,
    ):
        ctx.return_value.RawArray.return_value = shared
        ctx.return_value.RawValue.return_value = SimpleNamespace(value=0)
        ctx.return_value.Process.return_value = proc
        with (
            pytest.raises(attempt.TrialChanged, match="uncertain disposal")
            if mode == "release_failure"
            else pytest.raises(RuntimeError, match="case exceeded")
        ):
            worker_pool.run_trial_with_timeout(
                trial,
                case_timeout=1,
                result_dir=str(root),
                release_meta=None,
                agent_type="mock",
                model=None,
                max_steps=None,
                llm_provider=None,
                session_tag=None,
            )
    payload = ctx.return_value.Process.call_args.kwargs["kwargs"]
    required = trial_execution.WorkerOptions.__required_keys__
    assert len(required) == 7 and required <= payload.keys()
    assert not {"trace", "progress"} & payload.keys()
    assert release_vm.call_count == int(vm)
    saved = attempt.verify_claim(slot, attempt.claimed(shared))
    assert submission.read_text() == '{"answer": 42}'
    if mode == "release_failure":
        assert saved["status"] == "running"
        assert not {"end_time", "outcome", "score_status"} & saved.keys()
        grade.assert_not_called()
        assert not (slot / "eval_metrics.json").exists()
    else:
        if not vm:
            assert backend.stop_trial.call_count == 2
        assert saved["status"] == "finished" and saved["outcome"] == "success"
        grade.assert_called_once()


def test_live_registration_blocks_close_stamp(slot):
    data = dict(owner(slot, "a"), status="running", engine={})
    SessionStore().create_session(data)
    (slot / "run.json").write_text(json.dumps(data))
    with pytest.raises(TrialChanged):
        trial_record.stop_trial(Mock(), handle(slot))
    assert json.loads((slot / "run.json").read_text()) == data


def test_disconnected_remote_requires_disposal(slot):
    current = dict(
        owner(slot), remote=True, scenario_name="simple_bgp", status="running"
    )
    SessionStore().create_session(current)
    with patch("nika.remote.config.is_remote_enabled", return_value=False):
        with pytest.raises(RuntimeError, match="Reconnect"):
            close_session("case")
    assert SessionStore().is_running("case")


def test_retry_fifo_after_thread_start_failure(slot):
    trials = server._Trials(Mock())
    with (
        patch("threading.Thread.start", side_effect=RuntimeError),
        pytest.raises(RuntimeError),
    ):
        trials.stop({"handle": handle(slot).model_dump()})
    trial = trials._trials["case"]
    assert not trial.running and not trial.queue
    with patch("threading.Thread.start") as start:
        trials.stop({"handle": handle(slot).model_dump()})
        start.assert_called_once()


def test_second_read_and_exclusive_transcript(slot):
    data = owner(slot)
    (slot / "run.json").write_text(json.dumps(data))
    with (
        patch.object(trial_record, "read_json_record", return_value=owner(slot, "a")),
        pytest.raises(TrialChanged),
    ):
        trial_record.patch_trial_record(
            slot, lambda row: row.update(ready=True), agent_session_id="a"
        )
    assert json.loads((slot / "run.json").read_text()) == data
    transcript = slot / "messages.jsonl"
    transcript.write_text("kept")
    with patch("pathlib.Path.exists", return_value=False):
        trial_execution._ensure_messages_file(slot)
    assert transcript.read_text() == "kept"


def test_agent_endpoints_revoked_during_lookup(slot):
    from nika.engine_protocol import GatewayRequest

    runtime = engine.BenchmarkEngine()
    SessionStore().create_session(
        dict(owner(slot, "a"), scenario_name="simple_bgp", backend="kathara")
    )

    def close(*args, **kwargs):
        runtime.stop_trial(handle(slot), status="aborted")
        return []

    with (
        patch.object(engine, "session_mcp_servers", close),
        patch.object(runtime, "_stop_trial"),
        patch.object(runtime._gateways, "open") as opened,
        pytest.raises(EngineError),
    ):
        runtime.agent_endpoints(handle(slot), GatewayRequest(sandbox=False))
    opened.assert_not_called()


def test_confirmed_disposal_allows_disconnected_close(slot):
    current = dict(
        owner(slot),
        remote=True,
        scenario_name="simple_bgp",
        status="running",
        firecracker={"image": "x"},
        guest_disposed=True,
    )
    store = SessionStore()
    store.create_session(current)
    with patch("nika.remote.config.is_remote_enabled", return_value=False):
        close_session("case")
    assert not store.is_running("case")


def test_late_log_chunk_cannot_append_to_replacement(slot):
    from nika.remote.workflows import RemoteLogFollower

    record = slot / "run.json"
    record.write_text(json.dumps(owner(slot, "a")))

    def read(*args):
        record.write_text(json.dumps(owner(slot)))
        return SimpleNamespace(server_time=0, data="late", offset=4)

    follower = RemoteLogFollower(Mock(read_log=read), "case", slot)
    follower.poll()
    assert not list(slot.glob("*.jsonl"))


@pytest.mark.parametrize("replace", [True, False])
def test_single_case_requires_own_closed_record(slot, replace):
    backend = Mock()
    backend.start_trial.return_value = handle(slot)
    backend.begin.return_value = SimpleNamespace(
        task_description="test", scheduled=False
    )

    def stop(*args, **kwargs):
        if not replace:
            raise FileNotFoundError("backend missing")
        (slot / "run.json").write_text(json.dumps(owner(slot, "a")))

    with (
        patch.object(trial_execution, "benchmark_engine", return_value=backend),
        patch.object(trial_execution, "engine_record", return_value={}),
        patch.object(
            trial_execution, "engine_checks_fault_presence", return_value=True
        ),
        patch.object(trial_execution, "start_agent"),
        patch.object(trial_execution, "_require_submission"),
        patch.object(trial_execution, "stop_trial", side_effect=stop),
        patch.object(trial_execution, "score_trial") as grade,
        pytest.raises(TrialChanged if replace else FileNotFoundError),
    ):
        trial_execution._run_engine_trial(
            {"task": {"scenario": "simple_bgp", "failure": "link_down"}},
            facts={},
            scheduled=False,
            summary="case",
            agent_type="mock",
            llm_provider=None,
            model=None,
            max_steps=None,
            result_dir=str(slot.parent),
            session_tag=None,
            release_meta=None,
            trial_id=None,
            trial_index=None,
            case_key=None,
        )
    grade.assert_not_called()
    assert not (slot / "messages.jsonl").exists()


@pytest.mark.parametrize("published", [False, True])
def test_lost_start_reply_abandons_only_original_attempt(slot, published):
    from nika.benchmark_engine.client import EngineClient
    from tests.benchmark.engine_helpers import REQUEST

    backend = Mock()
    backend.start_trial.side_effect = [handle(slot), handle(slot, "b")]
    trials = server._Trials(backend)
    req = REQUEST.model_copy(update={"session_id": "case", "trial_dir": str(slot)})
    client = EngineClient("http://unused", token="token")
    delayed = {}

    def call(operation, args, **kwargs):
        if operation == "start_trial":
            assert args["request"] == req.model_dump(mode="json")
            trials.start(args)
            if published:
                trials._drain(trials._trials["case"])
            raise KeyboardInterrupt
        assert operation == "stop_trial"
        delayed.update(args)
        return trials.stop(args).model_dump()

    with patch("threading.Thread.start"), patch.object(client, "_call", call):
        with pytest.raises(KeyboardInterrupt):
            client.start_trial(req)
        trials._drain(trials._trials["case"])
        backend.stop_trial.assert_called_once_with(handle(slot), status="aborted")
        trials.start({"request": req.model_dump(), "attempt": "B"})
        for stale in (delayed, {"handle": delayed["handle"], "status": "aborted"}):
            with pytest.raises(EngineError):
                trials.stop(stale)
        trials._drain(trials._trials["case"])
        assert trials.status({"session_id": "case"}).handle == handle(slot, "b")
        assert backend.stop_trial.call_count == 1


@pytest.mark.parametrize("primary_failed", [False, True])
def test_lower_rollback_after_replacement(slot, primary_failed):
    from contextlib import nullcontext

    from nika.execution import env_start, session_close

    session = Session()
    session._apply_session_meta(owner(slot, "a"))
    session.store.create_session(dict(owner(slot), status="running"))
    env = Mock()
    deployment = env_start._Deployment(
        env, session, "x", "x", "case", "containerlab", None, (), None
    )
    with (
        patch.object(session_close, "close_session", side_effect=OSError)
        if primary_failed
        else nullcontext(),
        patch.object(session_close, "_stop_session_record") as stop,
        patch.object(session_close, "remove_session_runtime_workdir") as remove,
        patch(
            "nika.runtime.containerlab.runtime.remove_orphaned_containerlab_management_network"
        ) as network,
    ):
        deployment.rollback(interrupted=False)
        for action in (stop, env.undeploy, remove, network):
            action.assert_not_called()


@pytest.mark.parametrize("begin", [False, True])
@pytest.mark.parametrize("recovered", [False, True])
def test_scheduler_recovery_stays_with_generation(slot, begin, recovered):
    runtime = engine.BenchmarkEngine()
    old = runtime._schedulers["case"] = Mock(recovery_complete=recovered)
    old.close.side_effect = OSError("journal" if recovered else "restore")
    runtime._owners["case"] = "a"
    req = TrialRequest(
        session_id="case",
        trial_dir=str(slot),
        task={"scenario": "simple_bgp", "failure": "link_down"},
    )
    with (
        patch.object(engine, "close_session") as close,
        patch.object(runtime, "_deploy", return_value="case"),
        patch(
            "nika.benchmark_engine.tasks.resolve_trial",
            return_value=SimpleNamespace(task=req.task, expected_root_causes=[]),
        ),
        patch("nika.schedule.schedule_for_task"),
        patch("nika.task_identity.benchmark_row_fingerprint", return_value="a" * 64),
        patch.object(engine, "Session") as factory,
        patch("nika.execution.schedule.SessionScheduler") as new,
        patch("nika.remote.config.is_remote_enabled", return_value=False),
    ):
        with pytest.raises(OSError):
            runtime.stop_trial(handle(slot))
        close.assert_called_once()
        assert bool(runtime._pending_recovery) is not recovered
        current = factory.return_value.load_running_session.return_value
        current.resolve_agent_session_id.return_value = "b"
        current.task_description = "task"
        b = runtime.start_trial(req)
        if begin:
            runtime.begin(b)
        assert not runtime._pending_recovery
        runtime.stop_trial(b)
        with pytest.raises(EngineError):
            runtime.stop_trial(handle(slot))
        assert not runtime._pending_recovery
        old.close.assert_called_once()
        assert new.return_value.close.call_count == int(begin)


@pytest.mark.parametrize(
    ("content", "error"),
    [
        (None, PermissionError),
        ("{", json.JSONDecodeError),
        ("{}", ValueError),
        ("[]", ValueError),
    ],
)
def test_unreadable_engine_record_retains_frontend(slot, content, error):
    from pathlib import Path

    from nika.utils.session_resolve import load_session_meta_for_close

    source = slot.parent / "engine"
    source.mkdir()
    path = source / "run.json"
    path.write_text(content or "{}")
    frontend = dict(owner(slot, "a"), status="running", engine={})
    (slot / "run.json").write_text(json.dumps(frontend))
    read = Path.read_text

    def read_file(self, *args, **kwargs):
        if self == path and content is None:
            raise PermissionError
        return read(self, *args, **kwargs)

    def resolve(*args, **kwargs):
        return load_session_meta_for_close("case", session_dir=source)

    with (
        patch.object(Path, "read_text", read_file),
        patch.object(resume, "stop_recorded_trial", resolve),
    ):
        with pytest.raises(error):
            resolve()
        assert not resume.cleanup_benchmark_session(
            "case", slot, expected_record=frontend
        )
        assert json.loads((slot / "run.json").read_text()) == frontend


@pytest.mark.parametrize("phase", ["before", "registered", "published"])
@pytest.mark.parametrize("replace", [False, True])
def test_worker_hard_exit_registration_boundaries(slot, phase, replace):
    import multiprocessing
    import os
    import signal

    from nika.utils.session_store import launcher_nonce

    ctx = multiprocessing.get_context("fork")
    shared = ctx.RawArray("c", 4096)
    attempt.record_launch(slot, "nonce")

    def worker():
        attempt.claim.set(shared)
        launcher_nonce.set("nonce")
        if phase != "before":
            SessionStore().create_session(dict(owner(slot, "a"), status="running"))
        if phase == "published":
            trial_record._write_record(handle(slot), {})
        os.kill(os.getpid(), signal.SIGKILL)

    child = ctx.Process(target=worker)
    child.start()
    child.join(5)
    assert child.exitcode == -signal.SIGKILL
    store = SessionStore()
    if replace:
        store.create_session(dict(owner(slot), status="running"))
    with patch("nika.execution.session_close.close_session") as close:
        if replace:
            with pytest.raises(TrialChanged):
                worker_pool._recover_registration(slot, "case", "nonce")
            assert not resume.cleanup_benchmark_session(
                "case", slot, expected_record={}
            )
            assert store.get_session("case")["agent_session_id"] == "b"
        else:
            assert worker_pool._recover_registration(slot, "case", "nonce") == (
                phase == "registered"
            )
            if phase == "registered":
                assert close.call_args.kwargs["expected_agent_session_id"] == "a"
            if phase == "published":
                attempt.verify_claim(slot, attempt.claimed(shared))
        assert close.call_count == int(not replace and phase == "registered")


def test_resume_registration_with_launcher_nonce(slot):
    attempt.record_launch(slot, "nonce")
    store = SessionStore()
    store.create_session(
        dict(owner(slot, "a"), launcher_nonce="nonce", status="running")
    )

    def close(**kwargs):
        assert kwargs["expected_agent_session_id"] == "a"
        store.delete_session("case")

    with patch.object(resume, "close_session", close):
        assert resume.cleanup_benchmark_session("case", slot, expected_record={})
    assert not slot.exists()


@pytest.mark.parametrize("published", [False, True])
def test_resume_stops_registration_of_pinned_engine(slot, published):
    """Pinned engines store no launcher nonce, and 0.1.0 has no agent ID."""
    runtime = {
        k: v for k, v in owner(slot).items() if k not in ("agent_session_id", "status")
    }
    store = SessionStore()
    store.create_session(dict(runtime, status="running"))
    record = (
        {"session_id": "case", "created_at": "b", "engine": {}} if published else {}
    )
    if published:
        (slot / "run.json").write_text(json.dumps(record))
    attempt.record_launch(slot, "nonce")
    stop = Mock(side_effect=lambda *_, **__: store.delete_session("case") or True)
    clean = lambda: resume.cleanup_benchmark_session(  # noqa: E731
        "case", slot, expected_record=record
    )
    with patch.object(resume, "stop_recorded_trial", stop):
        assert not clean()
        with patch.object(resume, "recorded_engine", return_value={"image": "pin"}):
            with attempt.slot_lease(slot, worker=True):
                assert not clean()
            stop.assert_not_called()
            assert clean()
    assert stop.call_args.kwargs["agent_session_id"] is None
    assert not slot.exists()


def test_batch_grade_rechecks_owner_after_failure(slot):
    from unittest.mock import MagicMock

    path = slot / "run.json"
    path.write_text(json.dumps(owner(slot, "a")))

    def grade(*args, **kwargs):
        assert json.loads(path.read_text())["outcome"] == "success"
        assert (slot / "messages.jsonl").exists()
        path.write_text(json.dumps(owner(slot, "b")))
        raise OSError("scorer unavailable")

    with (
        patch.object(trial_execution, "score_trial", grade),
        pytest.raises(TrialChanged),
    ):
        trial_execution._finish_batch_trial(
            session_id="case",
            session_dir=slot,
            result_dir=None,
            trace=MagicMock(),
            handle=handle(slot),
            created_at="a",
        )
    assert json.loads(path.read_text()) == owner(slot, "b")


def test_abandon_transport_failure_retained_until_resolved(slot):
    from nika.benchmark_engine.client import EngineClient
    from nika.engine_protocol import TrialStatus
    from tests.benchmark.engine_helpers import REQUEST

    client = EngineClient("http://unused", token="token")
    req = REQUEST.model_copy(update={"session_id": "case", "trial_dir": str(slot)})
    settled = TrialStatus(session_id="case", state="stopped")
    deployed = TrialStatus(
        session_id="case", state="deployed", handle=handle(slot, "b")
    )
    with (
        patch.object(client, "_call", side_effect=OSError("offline")),
        patch.object(
            client, "_await", side_effect=[KeyboardInterrupt, settled, deployed]
        ) as send,
    ):
        with pytest.raises(KeyboardInterrupt):
            client.start_trial(req)
        assert client.start_trial(req) == handle(slot, "b")
        first, cleanup, retry = send.call_args_list
        assert cleanup.args[0] == "stop_trial"
        assert (
            first.args[1]["attempt"]
            == cleanup.args[1]["attempt"]
            != retry.args[1]["attempt"]
        )


def test_unconfirmed_local_stop_aborts_batch_under_continue_on_error(slot):
    from nika.workflows.benchmark import batch_scheduler
    from tests.benchmark.trial_helpers import batch_trial

    t1 = batch_trial(case_key="case1")
    t2 = batch_trial(case_key="case2")
    root = slot.parent.parent
    slot1 = trial_execution.trial_dir(root, t1.case_key, t1.trial_index)
    slot1.mkdir(parents=True)
    sid1 = attempt.store_session_id_for_trial(t1.trial_id, root)
    store = SessionStore()

    def make_proc(*args, **kwargs):
        proc = Mock(pid=42, exitcode=1)
        proc.is_alive.return_value = False
        nonce = kwargs["kwargs"]["vm_generation"]

        def start():
            store.create_session(
                dict(
                    owner(slot1, "a"),
                    session_id=sid1,
                    status="running",
                    launcher_nonce=nonce,
                )
            )

        proc.start.side_effect = start
        return proc

    with (
        patch("multiprocessing.get_context") as ctx,
        patch.object(worker_pool, "firecracker_enabled", return_value=False),
        patch.object(worker_pool, "benchmark_engine", return_value=Mock()),
        patch(
            "nika.execution.session_close.close_session",
            side_effect=RuntimeError("teardown failed"),
        ),
        pytest.raises(TrialChanged, match="Cannot confirm local stop"),
    ):
        ctx.return_value.RawArray.side_effect = lambda *_: SimpleNamespace(value=b"")
        ctx.return_value.RawValue.side_effect = lambda *_: SimpleNamespace(value=0)
        ctx.return_value.Process.side_effect = make_proc
        batch_scheduler.run_trials_batch(
            [t1, t2],
            continue_on_error=True,
            case_timeout=5,
            max_workers=1,
            endpoint_guard=Mock(),
            result_dir=str(root),
            release_meta=None,
            agent_type="mock",
            model=None,
            max_steps=None,
            llm_provider=None,
            session_tag=None,
        )
    assert ctx.return_value.Process.call_count == 1


@pytest.mark.parametrize("mode", ["retired", "stop_failed", "foreign_owner"])
def test_pinned_engine_failed_start_awaits_stop_attempt(slot, mode):
    from nika.benchmark_engine.client import EngineClient
    from tests.benchmark.trial_helpers import batch_trial

    trial = batch_trial(case_key="case_pin")
    root = slot.parent.parent
    trial_slot = trial_execution.trial_dir(root, trial.case_key, trial.trial_index)
    trial_slot.mkdir(parents=True)
    sid = attempt.store_session_id_for_trial(trial.trial_id, root)
    store = SessionStore()
    client = EngineClient("http://unused", token="token")
    shared = SimpleNamespace(value=b"")

    def make_proc(*args, **kwargs):
        proc = Mock(pid=42, exitcode=1)
        proc.is_alive.return_value = False

        def start():
            store.create_session(
                dict(
                    owner(trial_slot, "a"),
                    session_id=sid,
                    status="running",
                )
            )
            token = attempt.claim.set(shared)
            try:
                trial_record.record_failed_start(
                    TrialHandle(session_id=sid, trial_dir=str(trial_slot)), {}
                )
            finally:
                attempt.claim.reset(token)

        proc.start.side_effect = start
        return proc

    def stop_attempt(handle_arg, nonce, *, wait=True):
        if mode == "stop_failed":
            raise EngineError("engine unreachable")
        if mode == "retired":
            store.delete_session(sid)
        elif mode == "foreign_owner":
            store.delete_session(sid)
            store.create_session(
                dict(
                    owner(trial_slot, "foreign"),
                    session_id=sid,
                    status="running",
                    launcher_nonce="other-launcher",
                )
            )

    stop_mock = Mock(side_effect=stop_attempt)
    expected_exc = (
        pytest.raises(TrialChanged, match="Cannot confirm that the engine stopped")
        if mode == "stop_failed"
        else pytest.raises(TrialChanged, match="does not belong to this launcher")
        if mode == "foreign_owner"
        else pytest.raises(RuntimeError, match="trial worker exited with code 1")
    )
    with (
        patch("multiprocessing.get_context") as ctx,
        patch.object(worker_pool, "firecracker_enabled", return_value=False),
        patch.object(worker_pool, "benchmark_engine", return_value=client),
        patch.object(client, "stop_attempt", stop_mock),
        patch.object(trial_execution, "finalize_timed_out_trial"),
        expected_exc,
    ):
        ctx.return_value.RawArray.return_value = shared
        ctx.return_value.RawValue.return_value = SimpleNamespace(value=0)
        ctx.return_value.Process.side_effect = make_proc
        worker_pool.run_trial_with_timeout(
            trial,
            case_timeout=5,
            result_dir=str(root),
            release_meta=None,
            agent_type="mock",
            model=None,
            max_steps=None,
            llm_provider=None,
            session_tag=None,
        )
    stop_mock.assert_called_once()


@pytest.mark.parametrize("exits_on_stop", [True, False])
def test_case_timeout_closes_open_stages_before_stopping_worker(slot, exits_on_stop):
    from nika.utils.lifecycle import LifecycleTrace, open_stages
    from tests.benchmark.trial_helpers import batch_trial

    trial = batch_trial(case_key="case_timeout")
    root = slot.parent.parent
    trial_slot = trial_execution.trial_dir(root, trial.case_key, trial.trial_index)
    trial_slot.mkdir(parents=True)
    sid = attempt.store_session_id_for_trial(trial.trial_id, root)
    active = handle(trial_slot).model_copy(update={"session_id": sid})
    record = trial_record._write_record(
        active, {}, engine={}, ready=True, status="running"
    )
    shared = SimpleNamespace(value=b"")
    attempt.publish_claim(shared, record)
    trace = LifecycleTrace(
        trial_id=trial.trial_id,
        run_id=None,
        setup_mode="fresh",
        session_dir=trial_slot,
    )
    # Open a stage and leave it open when the worker times out.
    stage_cm = trace.stage("agent")
    stage_cm.__enter__()

    events_before_stop: list[dict] = []
    proc = Mock(pid=42, exitcode=-15 if exits_on_stop else None)
    stopped = False

    def is_alive():
        return True if not exits_on_stop else not stopped

    def terminate():
        nonlocal stopped
        if not events_before_stop:
            rows = [
                json.loads(line)
                for line in (trial_slot / "nika.jsonl").read_text().splitlines()
                if line.strip()
            ]
            events_before_stop.extend(rows)
        stopped = True

    proc.is_alive.side_effect = is_alive
    proc.terminate.side_effect = terminate

    with (
        patch("multiprocessing.get_context") as ctx,
        patch.object(worker_pool, "firecracker_enabled", return_value=False),
        patch.object(worker_pool, "benchmark_engine", return_value=Mock()),
        patch.object(trial_execution, "finalize_timed_out_trial"),
        pytest.raises(
            RuntimeError if exits_on_stop else TrialChanged,
        ),
    ):
        ctx.return_value.RawArray.return_value = shared
        ctx.return_value.RawValue.return_value = SimpleNamespace(value=0)
        ctx.return_value.Process.return_value = proc
        worker_pool.run_trial_with_timeout(
            trial,
            case_timeout=10,
            result_dir=str(root),
            release_meta=None,
            agent_type="mock",
            model=None,
            max_steps=None,
            llm_provider=None,
            session_tag=None,
        )

    assert proc.terminate.called
    stage_ends = [
        row["data"]
        for row in events_before_stop
        if row.get("event") == "stage_end"
        and row.get("data", {}).get("stage") == "agent"
    ]
    assert len(stage_ends) == 1
    assert stage_ends[0]["status"] == "timeout"
    assert "case timeout (10s)" in stage_ends[0].get("error", "")
    assert open_stages(trial_slot) == []


def test_sandbox_cleanup_warns_when_unregistered_and_worker_pool_primes_hook(
    slot, monkeypatch
):
    from nika.execution import sandbox_hooks, session_close

    monkeypatch.setattr(sandbox_hooks, "_cleanup_session", None)
    logged: list[tuple[str, str]] = []
    monkeypatch.setattr(
        session_close,
        "log_error_event",
        lambda event, msg, **kw: logged.append((event, msg)),
    )
    session_close.cleanup_session_sandbox(
        {"sandbox_name": "sbx-123", "scenario_name": "simple_bgp"},
        session_id="case",
    )
    assert logged and logged[0][0] == "sandbox_cleanup_unregistered"

    worker_pool._ensure_sandbox_hooks()
    assert sandbox_hooks.is_sandbox_cleanup_registered()
