"""Tests for trial benchmark runs (cases × K trials under result_dir)."""

from __future__ import annotations

import json
import os
import signal
from contextlib import nullcontext
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from nika.benchmark_engine import use_engine
from nika.benchmark_engine.client import EngineClient
from nika.benchmark_engine.protocol import Scores, TrialHandle
from nika.incident import HEALTHY_FAILURE
from nika.metrics import run_progress
from nika.release.candidate_context import row_to_case
from nika.release.catalog import (
    RUN_CONFIG_FILENAME,
    load_run_record,
)
from nika.release.freeze import (
    freeze_release,
    write_release_manifest,
)
from nika.release.load_config import normalize_benchmark_row
from nika.release.materialize import materialize_case
from nika.release.provenance import merge_run_config
from nika.task import task_definition
from nika.task_identity import (
    benchmark_row_fingerprint,
    task_id_for_row,
)
from nika.utils.lifecycle import open_stages
from nika.utils.session_artifacts import update_run_json
from nika.utils.session_store import SessionStore
from nika.workflows.benchmark import attempt
from nika.workflows.benchmark.attempt import WorkerState
from nika.workflows.benchmark.run import (
    run_benchmark_from_release,
    run_benchmark_trials,
)
from nika.workflows.benchmark.trial_execution import (
    _require_submission,
    finalize_timed_out_trial,
)
from nika.workflows.benchmark.trials import (
    expand_trials,
    is_valid_trial,
    scan_trials,
    store_session_id_for_trial,
    trial_dir,
    trial_dirname,
)
from nika.workflows.benchmark.worker_pool import (
    record_worker_crash,
    run_trial_with_timeout,
)
from nika.workflows.eval.session import TrialChanged
from tests.benchmark.trial_helpers import (
    ROW_A,
    ROW_B,
    finalize_ready_timeout,
    kill_worker_during_tool,
    mini_cases_yaml,
    run_offline_trial,
    write_agent_started,
    write_valid_trial,
)

_EXECUTE_TRIAL = "nika.workflows.benchmark.trial_execution.execute_trial"
_TIMED_TRIAL = "nika.workflows.benchmark.worker_pool.run_trial_with_timeout"

HEALTHY_ROW = {
    "scenario": "dc_clos",
    "failure": HEALTHY_FAILURE,
    "topo_size": "s",
    "inject": {},
}


def _read(directory, name="run.json"):
    return json.loads((directory / name).read_text(encoding="utf-8"))


def _seed_run(path, **fields):
    """Write just the run record of a trial interrupted before completion."""
    path.mkdir(parents=True)
    record = {"session_id": path.name, "status": "running", **fields}
    (path / "run.json").write_text(json.dumps(record))


def _write_infra_failure(path):
    write_valid_trial(path, outcome="agent_failed")
    assert update_run_json(path, lambda row: row.update(score_status="infra_error"))


def _complete_trial(trial, *, result_dir, infra_error=False, **kwargs):
    """Stand in for a batch worker and publish its artifacts."""
    path = trial_dir(Path(result_dir), trial.case_key, trial.trial_index)
    if infra_error:
        _write_infra_failure(path)
    else:
        write_valid_trial(path)


def _record_worker_releases_dir(exit_early, **kwargs):
    from nika.release.catalog import releases_dir
    from nika.workflows.benchmark._trial_worker import run_trial_worker

    def record(*_args, result_dir, **_kwargs):
        (Path(result_dir) / "worker-releases-dir").write_text(str(releases_dir()))
        if exit_early:
            raise SystemExit(0)

    with patch(_EXECUTE_TRIAL, side_effect=record):
        run_trial_worker(**kwargs)


def _die_before_recording(marker, **kwargs):
    """SIGKILL the first trial before run.json, then finish every later one."""
    if not marker.exists():
        marker.touch()
        os.kill(os.getpid(), signal.SIGKILL)
    _complete_trial(**kwargs)
    kwargs["worker_state"].value = WorkerState.COMPLETED


def _replaced_worker(phase, **kwargs):
    from nika.workflows.benchmark._trial_worker import run_trial_worker

    root = Path(kwargs["result_dir"]).parent

    def agent(path):
        (path / "submission.json").write_text('{"is_anomaly":false}')

    def replace_trial(handle, **_):
        replacement = dict(
            session_id=handle.session_id,
            agent_session_id="replacement",
            status="running",
        )
        (handle.trial_path / "run.json").write_text(json.dumps(replacement))
        if phase == "grade":
            raise RuntimeError("scorer disconnected")
        return {}

    # Registration races against a real pre-existing runtime. Other cases
    # replace the slot at the first frontend write or during grading.
    race = nullcontext()
    if phase == "setup":
        race = patch(
            "nika.workflows.benchmark.trial_execution.engine_record",
            lambda _, handle, __: replace_trial(handle),
        )
    elif phase == "grade":
        race = patch(
            "nika.benchmark_engine.engine.BenchmarkEngine.score",
            side_effect=replace_trial,
        )
    with (
        race,
        patch(_EXECUTE_TRIAL, side_effect=lambda **_: run_offline_trial(root, agent)),
    ):
        run_trial_worker(**kwargs)


@pytest.fixture
def spawn_worker(tmp_path, monkeypatch):
    """Give each spawned interpreter private state before it imports NIKA."""
    monkeypatch.setenv("NIKA_STATE_DIR", str(tmp_path / "state"))
    return partial(patch, "nika.workflows.benchmark._trial_worker.run_trial_worker")


@pytest.mark.contract
@pytest.mark.parametrize("phase", ["registration", "setup", "grade"])
def test_replaced_worker_skips_crash_cleanup_and_retry(
    tmp_path, spawn_worker, single_options, phase, trial
):
    result = tmp_path / "run"
    if phase == "registration":
        # Register the winner in the worker's isolated runtime, before run.json.
        store = SessionStore(tmp_path / "sessions", tmp_path / "sessions.db")
        sid = store_session_id_for_trial(trial.trial_id, str(result))
        store.create_session({"session_id": sid, "agent_session_id": "winner"})
    with (
        spawn_worker(partial(_replaced_worker, phase)),
        patch(
            "nika.workflows.benchmark.trial_execution.finalize_timed_out_trial"
        ) as finalize,
        pytest.raises(TrialChanged),
    ):
        run_benchmark_trials(
            **single_options,
            case_timeout=30,
            check_images=False,
            retry_passes=1,
            continue_on_error=True,
        )
    finalize.assert_not_called()
    assert not (result / "worker-crashes").exists()
    if phase == "registration":
        assert store.get_session(sid)["agent_session_id"] == "winner"
        assert not list((result / "trials").glob("*/run.json"))
        return
    (slot,) = (result / "trials").iterdir()
    assert _read(slot) == dict(
        session_id=store_session_id_for_trial(slot.name, str(result)),
        agent_session_id="replacement",
        status="running",
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "exit_early", [False, True], ids=["completed", "early-zero-exit"]
)
def test_spawned_release_worker_keeps_parent_progress_and_releases_dir(
    tmp_path, monkeypatch, capsys, trial, spawn_worker, exit_early
):
    from nika.workflows.benchmark.display import BenchmarkProgress

    progress = BenchmarkProgress(1, output_mode="agent")
    releases_root = tmp_path / "releases"
    monkeypatch.setattr("nika.release.catalog.RELEASES_DIR", releases_root)
    trial = replace(trial, row=None)
    progress.start_trial(trial.trial_id, "release task", tmp_path)
    # Replace trial execution inside the child so this exercises spawn without Docker.
    with (
        spawn_worker(partial(_record_worker_releases_dir, exit_early)),
        pytest.raises(RuntimeError, match="code 0 before recording its trial")
        if exit_early
        else nullcontext(),
    ):
        run_trial_with_timeout(
            trial,
            progress=progress,
            case_timeout=0,
            agent_type="mock",
            llm_provider=None,
            model=None,
            max_steps=None,
            result_dir=str(tmp_path),
            session_tag=None,
            release_meta=None,
        )

    output = capsys.readouterr().out
    assert output.index("phase  deploy  release task") < output.index(
        "phase  agent  release task"
    )
    assert (tmp_path / "worker-releases-dir").read_text() == str(releases_root)
    if exit_early:
        crash = _read(tmp_path / "worker-crashes", f"{trial.trial_id}.json")
        assert crash == {"exit_code": 0, "signal": None, "last_error": None}
        assert not (tmp_path / "trials" / trial.trial_id / "run.json").exists()
    else:
        assert not (tmp_path / "worker-crashes").exists()


def _batch_options(tmp_path, *, rows=None, n_trials=2):
    return dict(
        benchmark_file=str(mini_cases_yaml(tmp_path / "cases.yaml", rows=rows)),
        agent_type="mock",
        llm_provider=None,
        model="mock-v1",
        max_steps=None,
        n_trials=n_trials,
        result_dir=str(tmp_path / "run"),
    )


@pytest.fixture
def single_options(tmp_path):
    return _batch_options(tmp_path, rows=[ROW_A], n_trials=1)


@pytest.fixture
def batch_options(tmp_path):
    return _batch_options(tmp_path)


@pytest.fixture(name="trial")
def one_trial():
    (trial,) = expand_trials([ROW_A], n_trials=1)
    return trial


@pytest.fixture
def resume_slot(tmp_path, trial):
    root = tmp_path / "run"
    path = trial_dir(root, trial.case_key, trial.trial_index)
    scan = partial(scan_trials, trials=[trial], result_dir=root, resume=True)
    return path, scan


@pytest.mark.contract
class TestTrialPlan:
    def test_trial_directories_and_labels_match_the_plan(self):
        trials = expand_trials([ROW_A, ROW_B], n_trials=2)
        keys = [
            "dc_clos__link_down__s__h3566275c1949",
            "dc_clos__link_flap__s__h5bcbcbe7247d",
        ]
        assert [(t.case_key, t.trial_index, t.trial_id) for t in trials] == [
            (key, i, f"{key}__t{i:02d}") for i in (1, 2) for key in keys
        ]
        assert len(trials[0].trial_id) <= 48
        with pytest.raises(ValueError):
            trial_dirname("../foreign", 1)
        assert trial_dirname(keys[0], 12) == f"{keys[0]}__t12"
        assert trials[0].label == "dc_clos/link_down s host=client_1_1 intf=eth0 t01"
        row = {
            **ROW_A,
            "scenario": "campus_lan",
            "inject": {"intf_name": "eth0", "host_name": "backend_web_0"},
        }
        assert (
            expand_trials([row], n_trials=2)[1].label
            == "campus_lan/link_down s host=backend_web_0 intf=eth0 t02"
        )

    def test_is_valid_trial_requires_artifacts(self, tmp_path: Path) -> None:
        path = tmp_path / "t01"
        _seed_run(path, status="finished", outcome="success")
        assert not is_valid_trial(path)
        write_valid_trial(path, outcome="success")
        assert is_valid_trial(path)
        (path / "schedule-status.json").write_text('{"completed":"false"}')
        assert not is_valid_trial(path)


@pytest.mark.contract
class TestTrialRecovery:
    @pytest.mark.parametrize(
        ("rows", "repeats"),
        [([ROW_A, ROW_B], 1), ([ROW_A], 2)],
        ids=["two-tasks", "two-trials"],
    )
    def test_scan_cleans_only_requested_slots_after_confirmation(
        self, tmp_path, rows, repeats
    ):
        trials = expand_trials(rows, n_trials=repeats)
        new_root = tmp_path / "new"
        assert scan_trials(
            trials=trials, result_dir=new_root, resume=True, mutate=False
        ) == (2, [0, 1])
        assert not new_root.exists()
        done, running = [trial_dir(tmp_path, t.case_key, t.trial_index) for t in trials]
        write_valid_trial(done)
        _seed_run(running)
        options = dict(trials=trials, result_dir=tmp_path, announce=False)
        for resume, expected in [(True, (1, [1])), (False, (2, [0, 1]))]:
            assert scan_trials(**options, resume=resume, mutate=False) == expected
            assert done.exists() and running.exists()
        assert scan_trials(**options, resume=True) == (1, [1])
        assert is_valid_trial(done) and not running.exists()

    @pytest.mark.parametrize(
        ("state", "resume", "retry"),
        [
            ("running", True, True),
            ("success", False, True),
            ("agent_failed", True, False),
            ("infra_error", True, True),
        ],
    )
    def test_resume_compares_trial_and_score_status(
        self, resume_slot, state, resume, retry
    ):
        path, scan = resume_slot
        record = path / "run.json"
        if state == "running":
            _seed_run(path)
        elif state == "infra_error":
            _write_infra_failure(path)
        else:
            write_valid_trial(path, outcome=state)
            if state == "agent_failed":
                assert not (path / "submission.json").exists()
                assert is_valid_trial(path)

        original = record.read_bytes()
        expected = (1, [0]) if retry else (0, [])
        for mutate in (False, True):
            assert scan(resume=resume, mutate=mutate) == expected
            if retry and mutate:
                assert not path.exists()
            else:
                assert record.read_bytes() == original
        if not retry:
            assert is_valid_trial(path)

    @pytest.mark.parametrize(
        ("outcome", "persisted", "started", "expected"),
        [
            ("success", None, False, "scored"),
            ("success", "grading_error", False, "grading_error"),
            ("agent_failed", None, True, "no_submission"),
            pytest.param("agent_failed", None, False, None, id="agent-never-started"),
        ],
    )
    def test_resume_restores_missing_outcome(
        self, resume_slot, outcome, persisted, started, expected
    ):
        path, scan = resume_slot
        write_valid_trial(path, outcome=outcome)
        if started:
            write_agent_started(path)
        record = path / "run.json"
        meta = _read(path)
        if persisted:
            meta["score_status"] = persisted
        del meta["outcome"]
        record.write_text(json.dumps(meta))
        assert not is_valid_trial(path)
        if outcome == "agent_failed":
            metrics = path / "eval_metrics.json"
            if started:
                metrics.unlink()
            with patch("nika.workflows.benchmark.trials.cleanup_benchmark_session"):
                assert scan() == (1, [0])
            if expected is None:
                return
            metrics.write_text("{}")
        with patch(
            "nika.workflows.benchmark.trials.update_run_json",
            side_effect=OSError("disk full"),
        ):
            assert scan() == (1, [])
            assert _read(path) == meta
        assert scan() == (0, [])
        assert is_valid_trial(path)
        healed = _read(path)
        assert healed["outcome"] == outcome
        assert healed["score_status"] == expected

    def test_resume_scores_a_solved_trial_through_the_engine(self, resume_slot) -> None:
        from nika.workflows.eval.session import score_trial

        path, scan = resume_slot
        write_valid_trial(path, outcome="success")
        metrics = path / "eval_metrics.json"
        metrics.unlink()
        assert not is_valid_trial(path)
        engine = Mock()
        engine.score.side_effect = [
            Scores(status="scored", scoring_id="rule-based", metrics={"rca_f1": score})
            for score in (0.5, 1.0, 1.0)
        ]
        with use_engine(engine):
            assert scan() == (0, [])
            engine.score.assert_called_once()
            assert engine.score.call_args.args[0].session_id == path.name
            assert is_valid_trial(path)
            assert _read(path, metrics.name)["rca_f1"] == 0.5

            # A regrade interrupted between publishing run.json and the
            # metrics file must not leave an apparently complete attempt.
            replace = os.replace

            def fail_metrics(src, dst):
                if Path(dst) == metrics:
                    raise OSError("cannot publish metrics")
                return replace(src, dst)

            handle = TrialHandle(session_id=path.name, trial_dir=str(path))
            with (
                patch("os.replace", fail_metrics),
                pytest.raises(OSError, match="cannot publish"),
            ):
                score_trial(engine, handle)
            assert not list(path.glob(".*.tmp"))
            assert _read(path, metrics.name)["rca_f1"] == 0.5
            assert not is_valid_trial(path)
            assert scan(mutate=False) == (1, [0])
            assert scan() == (0, [])
            published = _read(path, metrics.name)
            assert published == _read(path)["eval_metrics"]
            assert published["rca_f1"] == 1.0

    def test_resume_never_publishes_a_grade_into_a_replaced_trial(self, resume_slot):
        path, scan = resume_slot
        write_valid_trial(path)
        # A boolean is invalid, even when equal to the embedded number.
        assert update_run_json(
            path,
            lambda row: row.update(
                agent_session_id="first", eval_metrics={"latency": 1.0}
            ),
        )
        metrics = path / "eval_metrics.json"
        metrics.write_text('{"latency":true}')
        assert not is_valid_trial(path)
        replacement = dict(
            session_id=path.name,
            session_dir=str(path),
            agent_session_id="second",
            status="running",
        )
        store = SessionStore()

        def score(*args, **kwargs):
            store.create_session(replacement)
            (path / "run.json").write_text(json.dumps(replacement))
            metrics.write_text('{"latency":42}')
            return Scores(
                status="scored", scoring_id="latency", metrics={"latency": 0.5}
            )

        with patch(
            "nika.benchmark_engine.engine.BenchmarkEngine.score", side_effect=score
        ):
            assert scan() == (1, [])
        assert _read(path) == replacement and _read(path, metrics.name) == {
            "latency": 42
        }
        assert store.index.get_row(path.name)["status"] == "running"

    @pytest.mark.parametrize("submitted", [False, True])
    def test_grader_outage_preserves_trial_for_the_recorded_scorer(
        self, tmp_path: Path, resume_slot, submitted: bool
    ) -> None:

        def agent(path):
            write_agent_started(path)
            update_run_json(path, lambda meta: meta.update(scoring_id="latency-v2"))
            if submitted:
                (path / "submission.json").write_text(
                    '{"is_anomaly": false, "root_causes": []}'
                )

        with patch(
            "nika.workflows.benchmark.trial_execution.score_trial",
            side_effect=RuntimeError("offline"),
        ):
            sid, path = run_offline_trial(tmp_path, agent)
        metrics = path / "eval_metrics.json"
        assert not metrics.exists()
        trace = path / "messages.jsonl"
        saved = trace.read_bytes()
        slot, scan = resume_slot
        assert slot == path

        def assert_pending():
            assert scan() == (1, [])
            assert not metrics.exists()
            assert trace.read_bytes() == saved

        status = "scored" if submitted else "no_submission"
        with patch("nika.benchmark_engine.engine.BenchmarkEngine.score") as score:
            score.return_value = Scores(
                status=status, scoring_id="wrong", metrics={"rca_f1": 0.0}
            )
            assert_pending()
            score.return_value = Scores(
                status=status,
                scoring_id="latency-v2",
                metrics={"latency_ms": 2.5 if submitted else None},
            )
            previous = (path / "run.json").read_bytes()
            with patch(
                "nika.utils.session.Session.update_run_meta",
                side_effect=OSError("disk full"),
            ):
                assert_pending()
                assert not list(path.glob(".*.tmp"))
                assert (path / "run.json").read_bytes() == previous
            assert scan() == (0, [])
            assert [call.args[0].session_id for call in score.call_args_list] == [
                sid
            ] * 3
        payload = _read(path, metrics.name)
        assert "latency_ms" in payload and "rca_f1" not in payload
        assert _read(path)["score_status"] == status

    @pytest.mark.parametrize("resume", [True, False])
    def test_blocked_trial_paths_remain_pending(self, tmp_path, resume):
        trials = expand_trials([ROW_A], n_trials=2)
        slots = tmp_path / "trials"
        slots.symlink_to(tmp_path / "absent")
        options = dict(trials=trials, result_dir=tmp_path, resume=resume)
        for mutate in (False, True):
            assert scan_trials(**options, mutate=mutate) == (2, [])
        assert slots.is_symlink() and not slots.exists()
        slots.unlink()
        slots.mkdir()
        occupied = slots / trials[0].trial_id
        occupied.write_bytes(b"keep")
        for mutate in (False, True):
            assert scan_trials(**options, mutate=mutate) == (2, [1])
        assert occupied.read_bytes() == b"keep"

    @pytest.mark.parametrize("blocked_only", [True, False])
    def test_plan_counts_blocked_trials_as_pending(
        self, tmp_path, blocked_only, capsys
    ):
        options = _batch_options(tmp_path, rows=[ROW_A], n_trials=3)
        blocked, ready, done = expand_trials([ROW_A], n_trials=3)
        root = tmp_path / "run"
        _complete_trial(done, result_dir=root)
        slot = root / "trials" / blocked.trial_id
        slot.write_bytes(b"keep")
        with (
            patch("nika.workflows.benchmark.run.confirm_run", return_value=True) as ask,
            patch("nika.workflows.benchmark.run.write_progress") as progress,
            patch(_EXECUTE_TRIAL, side_effect=_complete_trial) as worker,
        ):
            run_benchmark_trials(
                **options,
                task_ids=[blocked.trial_id] if blocked_only else None,
                check_images=False,
                output_mode="agent",
            )
        output = capsys.readouterr().out
        assert slot.read_bytes() == b"keep"
        assert blocked.label in output.split("Pending (", 1)[1]
        if blocked_only:
            assert "1/1 run(s) remaining (0 already complete)" in output
            ask.assert_not_called()
            progress.assert_not_called()
            worker.assert_not_called()
        else:
            assert "2/3 run(s) remaining (1 already complete)" in output
            assert progress.call_args.kwargs["completed_trials"] == 1
            assert progress.call_args.kwargs["pending_trials"] == 2
            assert [call.args[0].trial_id for call in worker.call_args_list] == [
                ready.trial_id
            ]

    @pytest.mark.parametrize("conflict", ["active", "index-only", "unreadable-run"])
    def test_scan_preserves_slots_without_a_safe_cleanup(self, tmp_path, conflict):
        trials = expand_trials([ROW_A], n_trials=2)
        paths = [trial_dir(tmp_path, t.case_key, t.trial_index) for t in trials]
        for path in paths:
            _seed_run(path)
        if conflict == "unreadable-run":
            (tmp_path / "run.json").write_text("{not json")
            assert scan_trials(trials=trials, result_dir=tmp_path, resume=True) == (
                2,
                [],
            )
            assert all(path.is_dir() for path in paths)
            return

        store = SessionStore()
        resume = conflict == "active"
        sid = trials[0].trial_id
        foreign = {"session_id": sid, "session_dir": str(tmp_path / "another" / sid)}
        store.create_session(foreign)
        if not resume:
            (store.sessions_dir / f"{sid}.json").unlink()  # Only the index survived.
        with patch(
            "nika.workflows.benchmark.resume.stop_recorded_trial", return_value=True
        ) as stop:
            assert scan_trials(trials=trials, result_dir=tmp_path, resume=resume) == (
                2,
                [1],
            )
        assert [call.args[0] for call in stop.call_args_list] == [trials[1].trial_id]
        assert (tmp_path / "trials" / sid / "run.json").is_file()
        assert store.index.get_row(sid)["session_dir"] == foreign["session_dir"]
        if resume:
            assert store.get_session(sid)["session_dir"] == foreign["session_dir"]

    @pytest.mark.parametrize("resume", [True, False])
    def test_unreadable_record_keeps_its_slot_and_names_it(
        self, tmp_path, resume, capsys
    ):
        trials = expand_trials([ROW_A], n_trials=1)
        slot = tmp_path / "trials" / trials[0].trial_id
        slot.mkdir(parents=True)
        (slot / "run.json").write_bytes(b"")
        scanned = scan_trials(trials=trials, result_dir=tmp_path, resume=resume)
        assert scanned == (1, []) and slot.is_dir()
        assert f"Cannot reuse {slot}: its run.json is unreadable" in (
            capsys.readouterr().out
        )

    def test_moved_results_still_count_and_are_never_called_unreadable(
        self, tmp_path, capsys
    ):
        done, unfinished = expand_trials([ROW_A], n_trials=2)
        old, new = tmp_path / "old", tmp_path / "new"
        _complete_trial(done, result_dir=old)
        _seed_run(trial_dir(old, unfinished.case_key, unfinished.trial_index))
        for slot in (old / "trials").iterdir():
            update_run_json(
                slot, lambda row, slot=slot: row.update(session_dir=str(slot))
            )
        old.rename(new)
        options = dict(trials=[done, unfinished], result_dir=new)
        explained: set[str] = set()
        for mutate in (False, True, False):
            assert scan_trials(
                **options, resume=True, mutate=mutate, explained=explained
            ) == (1, [])
        output = capsys.readouterr().out
        assert output.count("Cannot reuse") == 1 and str(old) in output
        assert "delete" not in output
        # Clearing every slot must not remove results recorded elsewhere.
        assert scan_trials(**options, resume=False) == (2, [])
        assert "delete" not in capsys.readouterr().out
        assert len(list((new / "trials").iterdir())) == 2

    @pytest.mark.parametrize("stored_outcome", [None, "success"])
    def test_resume_recovers_solved_trial_interrupted_before_metrics(
        self, resume_slot, stored_outcome: str | None
    ) -> None:
        path, scan = resume_slot
        fields = {"outcome": stored_outcome} if stored_outcome else {}
        _seed_run(path, status="finished", **fields)
        link = "pc1:eth0--router1:eth1"
        for file, cause in [
            ("ground_truth.json", {"resource": {"kind": "link", "name": link}}),
            ("submission.json", {"resource_id": f"link/{link}"}),
        ]:
            value = {
                "is_anomaly": True,
                "root_causes": [{**cause, "fault_type": "link_down"}],
            }
            (path / file).write_text(json.dumps(value))
        # A hard kill may leave the final JSONL record truncated. Recovery of
        # rule-based scores must not depend on a perfectly flushed trace.
        (path / "messages.jsonl").write_text('{"event":', encoding="utf-8")

        _, pending = scan()

        assert pending == []
        assert path.exists()
        assert is_valid_trial(path)
        run_meta = _read(path)
        assert run_meta["outcome"] == "success"
        metrics = _read(path, "eval_metrics.json")
        assert metrics["detection_score"] == 1.0
        assert metrics["localization_accuracy"] == 1.0
        assert metrics["rca_accuracy"] == 1.0


@pytest.mark.contract
class TestResumeIdentity:
    @pytest.mark.parametrize(
        ("field", "before", "after"),
        [
            ("submission", None, {"mode": "structured"}),
            ("submission", None, {"mode": "unstructured"}),
            ("n_trials", 2, 3),
            ("reasoning_effort", "low", "high"),
            ("max_tokens", None, 8192),
            ("max_tokens", 4096, 8192),
            ("agent_timeout_sec", None, 1800),
            ("agent_timeout_sec", 1800, 60),
            ("scoring", None, {"id": "different"}),
            ("schema_version", None, 1),
            ("schema_version", 1, 2),
            ("schema_version", True, 1),
            ("schema_version", 1, 1.0),
            ("provenance", {"engine": {}}, {"engine": {"image": "sha256:" + "a" * 64}}),
        ],
    )
    def test_resume_rejects_changed_identity(self, field, before, after):
        old = {"agent_type": "mock", "run_id": "keep"}
        if before is not None:
            old[field] = before
        error = {"schema_version": "schema", "provenance": "engine image"}.get(
            field, field
        )
        with pytest.raises(ValueError, match=error):
            merge_run_config(existing=old, proposed={**old, field: after})

    def test_resume_keeps_run_identity_and_records_distinct_launches(self):
        provenance = {
            "frontend": {"version": "1.0.0", "commit": "aaa", "dirty": False},
            "engine": {"release": "mini", "api": 1, "commit": "aaa", "dirty": False},
            "host": {"docker": "28.3.2", "kernel": "6.8.0"},
        }
        launch = dict(
            run_id="keep",
            agent_type="mock",
            model="mock-v1",
            reasoning_effort="high",
            schema_version=1,
            provenance=provenance,
            nika_git_commit="aaa",
            nika_git_dirty=False,
        )
        first = merge_run_config(existing=None, proposed=launch)
        assert first["run_id"] == "keep" and first["schema_version"] == 1
        assert first["provenance_history"] == [
            {**provenance, "recorded_at": first["created_at"]}
        ]
        with pytest.raises(ValueError, match="nika_git_history"):
            merge_run_config(
                existing=dict(first, nika_git_history=[None]), proposed=launch
            )
        first.pop("nika_git_history")  # Recover a missing initial snapshot.
        previous = dict(first, created_at="t0", updated_at="t0")
        same = merge_run_config(existing=previous, proposed=launch)
        assert same["provenance_history"] == first["provenance_history"]
        upgraded = {**provenance, "host": {"docker": "29.0.0", "kernel": "6.8.0"}}
        resumed = merge_run_config(
            existing=same,
            proposed=dict(
                launch, run_id="other", provenance=upgraded, nika_git_commit="bbb"
            ),
        )
        assert resumed["run_id"] == "keep" and resumed["reasoning_effort"] == "high"
        assert resumed["created_at"] == "t0"
        assert same["updated_at"] != "t0"
        assert resumed["nika_git_commit"] == "bbb" and resumed["provenance"] == upgraded
        assert [e["nika_git_commit"] for e in resumed["nika_git_history"]] == [
            "aaa",
            "bbb",
        ]
        assert resumed["nika_git_history"][0]["recorded_at"] == "t0"
        assert resumed["provenance_history"] == [
            *first["provenance_history"],
            {**upgraded, "recorded_at": resumed["updated_at"]},
        ]

    def test_config_run_refuses_mismatched_resume(self, tmp_path, single_options):
        with patch(_EXECUTE_TRIAL):
            run_benchmark_trials(**single_options)
            assert load_run_record(tmp_path / "run")["model"] == "mock-v1"
            with pytest.raises(ValueError, match="model"):
                run_benchmark_trials(**dict(single_options, model="mock-v2"))

            record = tmp_path / "run" / RUN_CONFIG_FILENAME
            legacy = _read(record.parent)
            digest = legacy.pop("task_grid_sha256")
            record.write_text(json.dumps(legacy))
            run_benchmark_trials(**single_options)
            saved = _read(record.parent)
            assert saved["task_grid_sha256"] == digest
            assert saved["identity_since"] == {"task_grid_sha256": saved["updated_at"]}
            cause = {
                "resource": {"kind": "interface", "node": "client_1_1", "name": "eth0"},
                "fault_type": "link_down",
            }
            mini_cases_yaml(
                tmp_path / "cases.yaml", rows=[dict(ROW_A, root_causes=[cause])]
            )
            with pytest.raises(ValueError, match="Benchmark tasks changed"):
                run_benchmark_trials(**single_options)
            assert load_run_record(tmp_path / "run") == saved


@pytest.mark.contract
class TestTrialOrchestration:
    @pytest.mark.parametrize("retry_passes", [0, 1])
    def test_resume_retries_sigkilled_worker(
        self, tmp_path: Path, retry_passes: int, trial, spawn_worker, single_options
    ) -> None:
        result_dir = tmp_path / "run"
        path = trial_dir(result_dir, trial.case_key, trial.trial_index)
        settings = dict(single_options, continue_on_error=True, check_images=False)
        with (
            spawn_worker(kill_worker_during_tool),
            patch("nika.workflows.benchmark.trial_execution._close_quietly"),
        ):
            run_benchmark_trials(**settings, case_timeout=30, retry_passes=retry_passes)

        meta = _read(path)
        crash = {
            "exit_code": -signal.SIGKILL,
            "signal": signal.SIGKILL,
            "last_error": f"tool stream closed unexpectedly (retry={bool(retry_passes)})",
        }
        assert meta["worker_crash"] == crash
        assert meta["outcome"] == "infra_failed"
        assert meta["score_status"] == "infra_error"
        assert not (path / "submission.json").exists()
        assert not (path / "eval_metrics.json").exists()
        # The runner ends the stage the killed worker left open.
        assert open_stages(path) == []
        lines = (path / "nika.jsonl").read_text(errors="replace").splitlines()
        ends = [json.loads(line) for line in lines if '"stage_end"' in line]
        assert [row["data"]["status"] for row in ends] == ["error"]

        def finish_trial(retried, **_kwargs):
            assert retried.trial_id == trial.trial_id
            assert not path.exists()
            write_valid_trial(path)

        with patch(_TIMED_TRIAL, side_effect=finish_trial) as rerun:
            run_benchmark_trials(**settings, case_timeout=30, resume=True)

        rerun.assert_called_once()
        assert is_valid_trial(path)
        saved = result_dir / "worker-crashes" / f"{path.name}.json"
        assert json.loads(saved.read_text(encoding="utf-8")) == crash

    @pytest.mark.parametrize("pinned", [False, True])
    @pytest.mark.parametrize("retry_passes", [0, 1])
    def test_worker_death_before_recording_fails_only_its_trial(
        self, tmp_path, spawn_worker, batch_options, pinned, retry_passes
    ):
        engine = EngineClient("http://unused", token="token") if pinned else None
        stopped = []
        with (
            spawn_worker(partial(_die_before_recording, tmp_path / "died")),
            use_engine(engine) if engine else nullcontext(),
            patch.object(
                EngineClient,
                "stop_attempt",
                lambda _, handle, attempt, *, wait: stopped.append(
                    (handle.trial_path, bool(attempt), wait)
                ),
            ),
        ):
            run_benchmark_trials(
                **batch_options,
                case_timeout=30,
                check_images=False,
                retry_passes=retry_passes,
                continue_on_error=True,
            )
        trials = tmp_path / "run/trials"
        (crash,) = (tmp_path / "run/worker-crashes").iterdir()
        assert _read(crash.parent, crash.name)["signal"] == signal.SIGKILL
        done = {path.name for path in trials.iterdir() if is_valid_trial(path)}
        assert len(done) == 3 + retry_passes
        assert (crash.stem in done) == bool(retry_passes)
        assert stopped == [(trials.resolve() / crash.stem, True, True)] * pinned

    def test_crash_report_survives_metadata_write_failure(
        self, tmp_path: Path, trial
    ) -> None:
        path = trial_dir(tmp_path, trial.case_key, trial.trial_index)
        shared = SimpleNamespace(value=b"")
        attempt.publish_claim(
            shared,
            {
                "session_id": trial.trial_id,
                "agent_session_id": "worker",
                "created_at": "2026-01-01T00:00:00Z",
            },
        )
        token = attempt.claim.set(shared)
        try:
            with patch(
                "nika.workflows.benchmark.worker_pool.update_run_json",
                side_effect=PermissionError("read-only trial directory"),
            ) as update:
                record_worker_crash(
                    tmp_path, path, exit_code=1, last_error="worker died"
                )
            update.assert_called_once()
        finally:
            attempt.claim.reset(token)

        report_path = tmp_path / "worker-crashes" / f"{trial.trial_id}.json"
        assert json.loads(report_path.read_text(encoding="utf-8")) == {
            "exit_code": 1,
            "signal": None,
            "last_error": "worker died",
        }

    @pytest.mark.parametrize("failure", ["trial", "setup"])
    def test_aborted_run_never_leaves_running_progress(self, batch_options, failure):
        start_monitor = "nika.workflows.benchmark.run._start_progress_monitoring"
        target = _TIMED_TRIAL if failure == "trial" else start_monitor
        with (
            patch(target, side_effect=RuntimeError("abort run")),
            pytest.raises(RuntimeError, match="abort run"),
        ):
            run_benchmark_trials(**batch_options, yes=True, check_images=False)
        (progress,) = run_progress.list_progress_docs()
        assert progress["status"] == "aborted" and progress["pending_trials"] == 4
        assert not run_progress.is_run_live(progress)

    def test_schedulers_isolate_runs_and_resume_only_pending_trials(
        self, tmp_path, batch_options
    ):
        trials = expand_trials([ROW_A, ROW_B], n_trials=2)
        expected = sorted(t.trial_id for t in trials)
        assert len(expected) == 4
        # Reuse the same plan in fresh siblings and a partially completed run.
        for name, batch_size, completed in [
            ("first", 1, 0),
            ("serial", 1, 0),
            ("parallel", 2, 0),
            ("resumed", 1, 2),
        ]:
            root = tmp_path / name
            for trial in trials[:completed]:
                _complete_trial(trial, result_dir=root)
            target = _EXECUTE_TRIAL if batch_size == 1 else _TIMED_TRIAL
            options = dict(batch_options, batch_size=batch_size, result_dir=str(root))
            with patch(target, side_effect=_complete_trial) as execute:
                run_benchmark_trials(**options, resume=True)
            assert execute.call_count == 4 - completed, name
            if completed:
                assert [call.args[0].trial_id for call in execute.call_args_list] == [
                    t.trial_id for t in trials[completed:]
                ]
            paths = root / "trials"
            assert sorted(p.name for p in paths.iterdir()) == expected, name
            assert all(is_valid_trial(paths / key) for key in expected), name

    @pytest.mark.parametrize(
        "retry_passes,expected_calls",
        [(0, 0), (1, 1), (2, 5)],
        ids=["blocked-on-resume", "blocked-on-retry", "other-trials-progress"],
    )
    def test_uncleanable_trial_stays_pending(
        self, tmp_path: Path, batch_options, capsys, retry_passes, expected_calls
    ) -> None:
        result_dir = tmp_path / "run"
        blocked, *done = expand_trials([ROW_A, ROW_B], n_trials=2)
        # With two retries, two other trials finish on successive passes.
        waiting = [t.trial_id for t in done[:2]] if retry_passes == 2 else []
        for trial in done[len(waiting) :]:
            _complete_trial(trial, result_dir=result_dir)
        path = trial_dir(result_dir, blocked.case_key, blocked.trial_index)

        attempts = {}

        def execute(trial, **kwargs):
            if trial.trial_id in waiting:
                attempts[trial.trial_id] = attempts.get(trial.trial_id, 0) + 1
                if attempts[trial.trial_id] == waiting.index(trial.trial_id) + 2:
                    _complete_trial(trial, **kwargs)
                return

            path.mkdir(parents=True)
            (path / "run.json").write_text('{"status":"running"}')

        if retry_passes != 1:
            execute(blocked)
        with (
            patch(
                "nika.workflows.benchmark.trials.cleanup_benchmark_session",
                return_value=False,
            ),
            patch(_EXECUTE_TRIAL, side_effect=execute) as worker,
        ):
            run_benchmark_trials(
                **batch_options,
                check_images=False,
                release_meta={"run_id": "retained"},
                retry_passes=retry_passes,
            )

        output = capsys.readouterr().out
        assert "could not be cleaned" in output and blocked.trial_id in output
        assert "All trials completed" not in output
        assert worker.call_count == expected_calls
        assert (path / "run.json").is_file()
        progress = _read(run_progress.benchmark_runs_dir(), "retained.json")
        assert progress["completed_trials"] == 3
        assert progress["pending_trials"] == 1

    def test_retry_does_not_overwrite_agent_failed(
        self, tmp_path: Path, trial, single_options
    ) -> None:
        result_dir = tmp_path / "run"
        failed = trial_dir(result_dir, trial.case_key, 1)
        write_valid_trial(failed, outcome="agent_failed", session_id=trial.trial_id)
        original = (failed / "run.json").read_text(encoding="utf-8")

        with patch(_EXECUTE_TRIAL) as mocked:
            run_benchmark_trials(**single_options, resume=True, retry_passes=2)
            mocked.assert_not_called()

        assert (failed / "run.json").read_text(encoding="utf-8") == original


@pytest.mark.contract
class TestAgentFailedFinalization:
    def test_missing_submission_is_an_agent_failure(self, tmp_path: Path) -> None:
        with pytest.raises(RuntimeError, match="without writing required submission"):
            _require_submission(tmp_path)

        (tmp_path / "submission.json").write_text("{}", encoding="utf-8")
        _require_submission(tmp_path)

    @pytest.mark.parametrize("failure", ["no-submission", "timeout"])
    def test_agent_failure_counts_as_a_finished_trial(self, tmp_path, trial, failure):
        started = {"event": "agent_start"}
        message = {"event": "llm_start"}
        if failure == "timeout":
            session_path = finalize_ready_timeout(
                trial,
                tmp_path,
                RuntimeError("case exceeded --case-timeout"),
                scenario_name="dc_clos",
                agent_start=started,
                message=message,
            )
        else:

            def agent(path):
                for name, event in [("nika", started), ("messages", message)]:
                    (path / f"{name}.jsonl").write_text(json.dumps(event) + "\n")

            sid, session_path = run_offline_trial(tmp_path, agent)
            root = tmp_path / "run"
            assert sid == store_session_id_for_trial(trial.trial_id, root)
            assert session_path == trial_dir(root, trial.case_key, 1)
        assert is_valid_trial(session_path)
        run_meta = _read(session_path)
        assert run_meta["outcome"] == "agent_failed"
        assert run_meta["score_status"] == "no_submission"
        assert run_meta["status"] == "finished"
        assert (session_path / "ground_truth.json").is_file()
        assert (session_path / "messages.jsonl").is_file()
        metrics = _read(session_path, "eval_metrics.json")
        assert metrics.get("rca_f1") == 0.0
        assert not (session_path / "submission.json").exists()

    def test_finalize_before_ready_keeps_error_status(
        self, tmp_path: Path, trial
    ) -> None:
        session_path = trial_dir(tmp_path, trial.case_key, trial.trial_index)
        session_path.mkdir(parents=True)

        with patch("nika.benchmark_engine.engine.close_session") as close:
            finalize_timed_out_trial(
                trial,
                result_dir=str(tmp_path),
                error=RuntimeError("trial worker exited with code 1"),
            )

        assert close.call_args.kwargs["status"] == "error"
        assert not is_valid_trial(session_path)


@pytest.mark.contract
class TestReleaseRunMetadata:
    @pytest.mark.parametrize("external", [False, True])
    def test_release_writes_stable_run_config(self, tmp_path: Path, external) -> None:
        source = mini_cases_yaml(tmp_path / "cases_src.yaml", rows=[ROW_A])
        release = freeze_release(
            version="mini-release",
            source_cases=source,
            out_dir=tmp_path / "snapshot"
            if external
            else tmp_path / "releases" / "mini-release",
        )
        result_dir = tmp_path / "results"

        with (
            patch("nika.release.catalog.RELEASES_DIR", tmp_path / "releases"),
            patch("nika.release.catalog.verify_local_release_tasks"),
            patch(
                "nika.workflows.benchmark.batch_scheduler.run_trials_batch",
                return_value=[],
            ) as run_trials,
        ):
            if external:
                # A different task is installed under the same version.
                freeze_release(
                    version=release.version,
                    source_cases=mini_cases_yaml(tmp_path / "other.yaml", [ROW_B]),
                )
            options = dict(
                release_ref=str(release.root) if external else release.version,
                split="dev",
                llm_provider=None,
                model="mock-v1",
                max_steps=10,
                result_dir=str(result_dir),
                check_images=False,
                release=None if external else release,
                yes=True,
            )
            run_benchmark_from_release(**options, agent_type="mock", case_timeout=2400)
            first = load_run_record(result_dir)
            assert first is not None
            run_id = first["run_id"]
            assert first["n_trials"] == release.n_trials
            assert first["version"] == release.version
            assert first["split_sha256"] == release.splits["dev"]["sha256"]
            assert first["max_tokens"] is None
            assert (result_dir / RUN_CONFIG_FILENAME).is_file()
            assert not (result_dir / "benchmark_job.json").exists()
            assert run_trials.call_args.kwargs["continue_on_error"] is True

            run_benchmark_from_release(
                **options, agent_type="mock", continue_on_error=False
            )
            assert run_trials.call_args.kwargs["continue_on_error"] is False
            assert load_run_record(result_dir)["run_id"] == run_id

            with pytest.raises(ValueError, match="agent_type"):
                run_benchmark_from_release(**options, agent_type="other.mock")

            if external:
                from nika.workflows.eval.report import build_summary_report

                # The bundled release has the same version but no matching task.
                release.root.rename(tmp_path / "moved")
                slot = result_dir / "trials" / f"{task_id_for_row(ROW_A)}__t01"
                write_valid_trial(slot, outcome="agent_failed")
                report = build_summary_report([slot], result_dir=result_dir)
                assert report.n_trials_present == report.n_agent_failed == 1
                assert report.n_trials_expected == release.n_trials
                first["local_task_list"]["task_file_sha256"] = "different"
                (result_dir / RUN_CONFIG_FILENAME).write_text(json.dumps(first))
                with pytest.raises(ValueError, match="Saved task list"):
                    build_summary_report([slot], result_dir=result_dir)

    def test_injection_and_telemetry_affect_case_identity(self):
        row = normalize_benchmark_row({**ROW_A, "telemetry": ["netflow"]})
        assert row["telemetry"] == ["netflow"]
        assert "telemetry" not in normalize_benchmark_row(ROW_A)
        original = task_id_for_row(ROW_A)
        assert original == "dc_clos__link_down__s__h3566275c1949"
        for variant in [
            row,
            {**ROW_A, "inject": {"host_name": "pc2", "intf_name": "eth0"}},
        ]:
            assert task_id_for_row(variant) != original, variant
            assert benchmark_row_fingerprint(variant) != benchmark_row_fingerprint(
                ROW_A
            ), variant
        with pytest.raises(ValueError, match="Unknown telemetry"):
            normalize_benchmark_row({**ROW_A, "telemetry": ["sflow"]})
        # Selection export and release materialization keep the field.
        assert row_to_case(row)["telemetry"] == ["netflow"]
        assert materialize_case(task_definition(row))["telemetry"] == ["netflow"]

    def test_long_trial_directory_keeps_readable_case_prefix(self) -> None:
        row = {
            "scenario": "llmd_lab",
            "failure": "k8s_worker_apiserver_partition",
            "inject": {"control_node": "controller", "node_name": "worker1"},
        }
        key = task_id_for_row(row)
        dirname = trial_dirname(key, 1)
        assert dirname == "llmd_lab__k8s_worker_apiserv__h0e0b63d80bc1__t01"
        assert len(dirname) <= 48
        assert key != task_id_for_row(
            {**row, "inject": {**row["inject"], "node_name": "worker2"}}
        )

    @pytest.mark.parametrize(
        "infra_error,expected_counts",
        [(False, [0, 1, 2, 3]), (True, [0, 0, 1, 2])],
        ids=["all-scored", "first-infra-error"],
    )
    def test_runtime_progress_tracks_completed_trials(
        self, tmp_path: Path, infra_error, expected_counts, batch_options
    ) -> None:
        result_dir = tmp_path / "run"
        release_meta = {
            "run_id": "progress-test-run",
            "benchmark_id": "nika-bench",
            "version": "0.1.0",
            "agent_type": "mock",
            "model": "mock-v1",
        }
        progress_path = run_progress.benchmark_runs_dir() / "progress-test-run.json"
        counts = []

        def fake_trial(trial, **kwargs):
            counts.append(json.loads(progress_path.read_text())["completed_trials"])
            _complete_trial(
                trial, infra_error=infra_error and len(counts) == 1, **kwargs
            )

        with patch(_EXECUTE_TRIAL, side_effect=fake_trial) as worker:
            run_benchmark_trials(**batch_options, release_meta=release_meta)

        assert progress_path.is_file()
        progress = json.loads(progress_path.read_text(encoding="utf-8"))
        assert progress["status"] == "finished"
        assert progress["total_trials"] == 4
        assert counts == expected_counts
        assert progress["completed_trials"] == (3 if infra_error else 4)
        assert progress["pending_trials"] == int(infra_error)
        assert progress["result_dir"] == str(result_dir.resolve())
        assert progress["agent_type"] == "mock"
        assert progress["model"] == "mock-v1"
        job = load_run_record(result_dir)
        assert worker.call_count == 4
        for call in worker.call_args_list:
            source = call.kwargs["release_meta"]
            for key in ("nika_git_commit", "nika_git_dirty"):
                assert source[key] == job[key]


@pytest.fixture
def release_settings(tmp_path, monkeypatch, docker_daemon):
    """Create an isolated release for each real benchmark run and its resume."""
    monkeypatch.setattr("nika.release.catalog.RELEASES_DIR", tmp_path / "releases")
    monkeypatch.setattr(
        "nika.metrics.run_progress.benchmark_runs_dir",
        lambda: tmp_path / "benchmark_runs",
    )

    def build(version, rows, repeats=1):
        release = freeze_release(
            version=version,
            source_cases=mini_cases_yaml(tmp_path / "cases_src.yaml", rows=rows),
        )
        release = replace(release, defaults={**release.defaults, "n_trials": repeats})
        if repeats != 1:
            write_release_manifest(
                release.root,
                version=release.version,
                splits=release.splits,
                defaults=release.defaults,
                scoring=release.scoring,
                tools=release.tools,
                resources=release.resources,
                images=release.images,
            )
        assert release.case_count == len(rows)
        assert release.n_trials == repeats
        return dict(
            release_ref=version,
            release=release,
            split="dev",
            agent_type="mock",
            llm_provider=None,
            model="mock-v1",
            max_steps=20,
            result_dir=str(tmp_path / f"{version}-run"),
            case_timeout=0,
            check_images=False,
        )

    return build


@pytest.mark.e2e
class TestReleaseRunE2E:
    def test_mini_release_run_flow(self, tmp_path, release_settings):
        settings = release_settings("release-e2e", [ROW_A], repeats=2)
        release = settings["release"]
        result_dir = Path(settings["result_dir"])
        run_benchmark_from_release(**settings)

        job = load_run_record(result_dir)
        assert job is not None
        assert job["n_trials"] == 2
        assert job["official"] is True
        assert (result_dir / RUN_CONFIG_FILENAME).is_file()
        assert not (result_dir / "benchmark_job.json").exists()
        assert (result_dir / "RELEASE.lock.json").is_file()
        assert job["schema_version"] == 1
        provenance = job["provenance"]
        assert provenance["engine"]["api"] == 1
        assert provenance["engine"]["release"] == "release-e2e"
        assert provenance["engine"]["commit"] == job["nika_git_commit"]
        assert provenance["frontend"]["commit"] == job["nika_git_commit"]
        assert provenance["host"]["docker"] and provenance["host"]["kernel"]
        assert len(job["provenance_history"]) == 1

        row = release.cases[0]
        key = task_id_for_row(row)
        trial_paths = [trial_dir(result_dir, key, idx) for idx in (1, 2)]
        assert all(is_valid_trial(path) for path in trial_paths)
        for idx, trial_path in enumerate(trial_paths, start=1):
            trial_meta = _read(trial_path)
            assert trial_meta["status"] == "finished"
            assert trial_meta["outcome"] in {"success", "agent_failed"}
            assert trial_meta.get("trial_index") == idx
            assert trial_meta.get("trial_id") == trial_dirname(key, idx)
            assert trial_meta.get("benchmark_run_id") == job["run_id"]
            assert trial_meta.get("benchmark_id") == "nika-bench"

        from nika.workflows.leaderboard.pack import pack_leaderboard_submission
        from nika.workflows.leaderboard.validate import validate_leaderboard_submission
        from nika.workflows.leaderboard.validate_trajectories import (
            validate_trajectory_package,
        )
        from tests.leaderboard.test_pack_validate import _FULL_METADATA

        packed = pack_leaderboard_submission(
            result_dir,
            metadata=_FULL_METADATA,
            readme_text="# Mock agent\n\nReal Docker benchmark workflow.\n",
        )
        report = validate_leaderboard_submission(packed.scores_dir)
        assert report.ok, report.errors
        trajectories = validate_trajectory_package(
            packed.trajectories_dir, scores_dir=packed.scores_dir
        )
        assert trajectories.ok, trajectories.errors

        progress_path = tmp_path / "benchmark_runs" / f"{job['run_id']}.json"
        assert progress_path.is_file()
        progress = json.loads(progress_path.read_text(encoding="utf-8"))
        assert progress["status"] == "finished"
        assert progress["total_trials"] == 2
        assert progress["completed_trials"] == 2
        assert progress["pending_trials"] == 0
        assert progress["result_dir"] == str(result_dir.resolve())

        with patch(_TIMED_TRIAL) as launch:
            run_benchmark_from_release(**settings)
            launch.assert_not_called()


def _worker_without_submission(*, overflow, **worker_kwargs):
    """This spawn target runs the actual worker and scripts only the agent."""
    from nika.workflows.benchmark._trial_worker import run_trial_worker

    def agent(**kwargs):
        if kwargs.get("diagnosis_ready"):
            kwargs["diagnosis_ready"]()
        row = SessionStore().get_session(kwargs["session_id"])
        write_agent_started(Path(row["session_dir"]))
        if overflow:
            raise RuntimeError("context_length_exceeded")

    with patch("nika.workflows.benchmark.trial_execution.start_agent", agent):
        run_trial_worker(**worker_kwargs)


@pytest.mark.e2e
class TestAgentFailedResumeDockerE2E:
    def _run_release_twice(self, release_settings, *, overflow):
        settings = release_settings("agent-failed-e2e", [ROW_A])
        release = settings["release"]
        result_dir = Path(settings["result_dir"])
        with patch(
            "nika.workflows.benchmark._trial_worker.run_trial_worker",
            partial(_worker_without_submission, overflow=overflow),
        ):
            run_benchmark_from_release(**settings)

        trial_path = trial_dir(result_dir, task_id_for_row(release.cases[0]), 1)
        assert is_valid_trial(trial_path)
        run_meta = _read(trial_path)
        assert run_meta["outcome"] == "agent_failed"
        assert run_meta["status"] == "finished"
        assert (trial_path / "ground_truth.json").is_file()
        assert not (trial_path / "submission.json").exists()

        with patch(_TIMED_TRIAL) as launch:
            run_benchmark_from_release(**settings)
            launch.assert_not_called()
        return trial_path, run_meta

    def test_agent_failed_trial_is_skipped_on_resume(self, release_settings):
        self._run_release_twice(release_settings, overflow=False)

    def test_spawned_release_context_overflow_is_skipped_on_resume(
        self, release_settings
    ):
        trial_path, run_meta = self._run_release_twice(release_settings, overflow=True)
        assert run_meta["score_status"] == "no_submission"
        metrics = _read(trial_path, "eval_metrics.json")
        assert metrics["rca_f1"] == 0.0


@pytest.mark.e2e
class TestHealthyMockAgentE2E:
    def test_healthy_case_succeeds_with_fault_ontology_batch(
        self, release_settings, tmp_path, monkeypatch
    ):
        # The healthy sentinel must not reach the release fault ontology.
        settings = release_settings("healthy-mock-e2e", [HEALTHY_ROW, ROW_A])
        release = settings["release"]
        # Only the explicitly selected directory contains this version.
        monkeypatch.setattr("nika.release.catalog.RELEASES_DIR", tmp_path / "empty")
        settings["release_ref"] = str(release.root)
        result_dir = Path(settings["result_dir"])
        run_benchmark_from_release(**settings)
        healthy_row = next(
            row for row in release.cases if row["failure"] == HEALTHY_FAILURE
        )
        fault_row = next(
            row for row in release.cases if row["failure"] != HEALTHY_FAILURE
        )
        healthy_path = trial_dir(result_dir, task_id_for_row(healthy_row), 1)
        fault_path = trial_dir(result_dir, task_id_for_row(fault_row), 1)

        assert is_valid_trial(healthy_path)
        healthy_run = _read(healthy_path)
        assert healthy_run["outcome"] == "success", healthy_run
        assert healthy_run.get("agent_error") in (None, "")

        gt = _read(healthy_path, "ground_truth.json")
        assert gt.get("is_anomaly") is False
        assert gt.get("root_causes") == []

        submission = _read(healthy_path, "submission.json")
        assert submission.get("is_anomaly") is False
        assert submission.get("root_causes") == []

        metrics = _read(healthy_path, "eval_metrics.json")
        assert metrics["detection_score"] == 1.0
        assert metrics["rca_accuracy"] == 1.0

        assert is_valid_trial(fault_path)
        fault_run = _read(fault_path)
        assert fault_run["outcome"] == "success", fault_run
        assert fault_run["benchmark_version"] == release.version

        (healthy_path / "eval_metrics.json").unlink()
        with patch(_TIMED_TRIAL) as launch:
            run_benchmark_from_release(**settings)
            launch.assert_not_called()
        assert _read(healthy_path, "eval_metrics.json")["detection_score"] == 1.0


@pytest.mark.contract
def test_resume_warns_when_source_contains_uncommitted_edits(capsys):
    old = {"agent_type": "mock", "nika_git_commit": "same", "nika_git_dirty": True}
    merged = merge_run_config(existing=old, proposed=dict(old))
    assert "nika_git_dirty" in capsys.readouterr().out
    assert merged["nika_git_commit"] == "same"
    assert len(merged["nika_git_history"]) == 1


@pytest.mark.unit
def test_resume_uses_recorded_engine_and_retains_slot_on_failure(tmp_path):
    from nika.workflows.benchmark.resume import cleanup_benchmark_session

    root = tmp_path / "run"
    path = root / "trials" / "archived__t01"
    path.mkdir(parents=True)
    pin = {"tag": "published", "image": "sha256:recorded"}
    engine = Mock()
    engine.stop_trial.side_effect = [RuntimeError("engine unavailable"), None]
    with (
        patch(
            "nika.workflows.benchmark.engine_lifecycle.recorded_trial_engine",
            return_value=nullcontext(engine),
        ) as connect,
        patch("nika.workflows.benchmark.resume.close_session") as local,
        patch("nika.remote.client.RemoteClient.start_engine") as remote,
    ):
        for identity, cleaned in [
            (pin, False),
            ({**pin, "remote": "https://unconfigured.invalid"}, False),
            (pin, True),
        ]:
            record = {"schema_version": 1, "provenance": {"engine": identity}}
            (root / "run.json").write_text(json.dumps(record))
            removed = cleanup_benchmark_session("archived-session", path)
            assert removed is cleaned, identity
            assert path.is_dir() == (not cleaned)
        local.assert_not_called()
        remote.assert_not_called()
        assert [call.args for call in connect.call_args_list] == [(pin, path)] * 2
    (handle,) = engine.stop_trial.call_args.args
    assert (handle.session_id, handle.trial_dir) == ("archived-session", str(path))
    assert engine.stop_trial.call_args.kwargs == {"status": "aborted"}
    assert not path.exists()


@pytest.mark.contract
def test_python_and_yaml_launch_same_trials(tmp_path, monkeypatch):
    from nika.benchmark import RunConfig, Task, run
    from nika.run_config import get_run_config

    task = Task.model_validate(ROW_A)
    path = mini_cases_yaml(tmp_path / "tasks.yaml", rows=[ROW_A])
    original = get_run_config()
    monkeypatch.setenv("NIKA_CUSTOM_MODEL", "outside")
    plans = []
    for name, source in (("yaml", path), ("python", [task])):
        config = RunConfig.model_validate(
            {
                "agent": {"type": "mock", "model": "mock-v1"},
                "nika": {"result_dir": str(tmp_path / name)},
                "benchmark": {"case_timeout_sec": 0},
            }
        )
        with patch(_EXECUTE_TRIAL) as execute:
            assert run(source, config=config, n_trials=2) == tmp_path / name
        plans.append([call.args[0] for call in execute.call_args_list])
        assert get_run_config() is original
        assert os.getenv("NIKA_CUSTOM_MODEL") == "outside"
    assert plans[0] == plans[1]
    assert [trial.trial_id for trial in plans[0]] == [
        task.task_id + "__t01",
        task.task_id + "__t02",
    ]


@pytest.mark.unit
def test_resume_retains_slot_on_local_undeploy_error_then_cleans_on_retry(
    tmp_path: Path, monkeypatch
) -> None:
    """P0.1: failed local undeploy retains record/index/dir; retry cleans up."""
    from nika.workflows.benchmark.resume import cleanup_benchmark_session

    store = SessionStore(tmp_path / "sessions", tmp_path / "sessions.db")
    monkeypatch.setattr("nika.workflows.benchmark.resume.SessionStore", lambda: store)
    monkeypatch.setattr(
        "nika.execution.session_close.SessionStore", lambda *a, **kw: store
    )
    monkeypatch.setattr("nika.utils.session.SessionStore", lambda *a, **kw: store)

    sid = "dc_clos__link_down__t01"
    slot = tmp_path / "run" / "trials" / sid
    slot.mkdir(parents=True)
    record = {
        "session_id": sid,
        "agent_session_id": "agent-old-1",
        "scenario_name": "dc_clos",
        "lab_name": "dc_clos__lab1",
        "session_dir": str(slot),
        "status": "running",
        "backend": "kathara",
        "scenario_params": {"lab_name": "dc_clos__lab1", "backend": "kathara"},
    }
    (slot / "run.json").write_text(json.dumps(record), encoding="utf-8")
    store.create_session(record)

    env = Mock(backend="kathara")
    env.lab_exists.return_value = True
    env.undeploy.side_effect = [RuntimeError("undeploy failed"), None]
    with (
        patch("nika.remote.config.is_remote_enabled", return_value=False),
        patch("nika.execution.session_close.get_net_env_instance", return_value=env),
    ):
        assert cleanup_benchmark_session(sid, slot) is False
        assert slot.is_dir()
        assert (slot / "run.json").is_file()
        assert store.get_session(sid)["agent_session_id"] == "agent-old-1"
        assert store.index.get_row(sid) is not None

        assert cleanup_benchmark_session(sid, slot) is True
        assert not slot.exists()
        assert store.index.get_row(sid) is None
        with pytest.raises(FileNotFoundError):
            store.get_session(sid)


@pytest.mark.unit
@pytest.mark.parametrize("with_agent_id", [True, False])
def test_resume_cleanup_preserves_completed_replacement_attempt(
    tmp_path: Path, monkeypatch, with_agent_id: bool
) -> None:
    """P0.2: a replacement attempt that starts AND finishes during cleanup is preserved."""
    from nika.workflows.benchmark.resume import cleanup_benchmark_session

    store = SessionStore(tmp_path / "sessions", tmp_path / "sessions.db")
    monkeypatch.setattr("nika.workflows.benchmark.resume.SessionStore", lambda: store)

    sid = "dc_clos__link_down__t01"
    slot = tmp_path / "run" / "trials" / sid
    slot.mkdir(parents=True)
    old_record = {
        "session_id": sid,
        "session_dir": str(slot),
        "status": "running",
        "created_at": "2026-01-01T00:00:00",
        **({"agent_session_id": "agent-old"} if with_agent_id else {}),
    }
    (slot / "run.json").write_text(json.dumps(old_record), encoding="utf-8")
    store.create_session(old_record)

    new_record = {
        "session_id": sid,
        "session_dir": str(slot),
        "status": "finished",
        "outcome": "success",
        "created_at": "2026-01-01T00:05:00",
        "end_time": "2026-01-01T00:06:00",
        **({"agent_session_id": "agent-new"} if with_agent_id else {}),
    }

    def simulate_replacement_start_and_finish(*_args, **_kwargs) -> bool:
        # Old runtime ends, and a replacement attempt runs and finishes cleanly
        # (leaving NO live runtime doc in SessionStore).
        store.delete_session(sid, status="aborted")
        store.index_closed_run(sid, new_record)
        (slot / "run.json").write_text(json.dumps(new_record), encoding="utf-8")
        (slot / "submission.json").write_text('{"is_anomaly": true}', encoding="utf-8")
        return True

    with patch(
        "nika.workflows.benchmark.resume.stop_recorded_trial",
        side_effect=simulate_replacement_start_and_finish,
    ):
        assert cleanup_benchmark_session(sid, slot) is False

    assert slot.is_dir()
    assert json.loads((slot / "run.json").read_text(encoding="utf-8")) == new_record
    assert (slot / "submission.json").is_file()
    assert store.index.get_row(sid) is not None


@pytest.mark.unit
def test_trial_record_and_stop_reject_replacement_and_missing_record(
    tmp_path: Path, monkeypatch
) -> None:
    """P0.3: stop_trial and update_session raise TrialChanged on ownership loss or missing run.json."""
    from nika.engine_protocol import TrialHandle
    from nika.workflows.benchmark.trial_record import TrialRecord, stop_trial
    from nika.workflows.eval.session import TrialChanged

    store = SessionStore(tmp_path / "sessions", tmp_path / "sessions.db")
    monkeypatch.setattr(
        "nika.workflows.benchmark.trial_record.SessionStore", lambda: store
    )
    monkeypatch.setattr("nika.utils.session.SessionStore", lambda: store)

    slot = tmp_path / "trials" / "slot-1"
    handle_a = TrialHandle(
        session_id="trial-1",
        trial_dir=str(slot),
        agent_session_id="agent-a",
    )
    record_a = TrialRecord.create(
        handle_a,
        engine={"release_version": "0.2.0", "environment": {}},
        facts={"scenario_name": "dc_clos"},
    )

    # Replacement attempt overwrites run.json while engine.stop_trial runs.
    replacement = {
        "session_id": "trial-1",
        "agent_session_id": "agent-b",
        "session_dir": str(slot),
        "status": "running",
        "ready": True,
        "created_at": "2026-01-02T00:00:00",
        "engine": {"release_version": "0.2.0", "environment": {}},
    }
    engine = Mock()

    def replace_during_stop(_handle, *, status="finished"):
        (slot / "run.json").write_text(json.dumps(replacement), encoding="utf-8")

    engine.stop_trial.side_effect = replace_during_stop
    with pytest.raises(TrialChanged):
        stop_trial(
            engine,
            handle_a,
            status="finished",
            created_at=getattr(record_a, "created_at", None),
        )
    # New agent's record must NOT be stamped with status=finished or end_time.
    saved = json.loads((slot / "run.json").read_text(encoding="utf-8"))
    assert saved == replacement

    # Disappearing run.json before ready=True must raise TrialChanged, not silently succeed.
    slot2 = tmp_path / "trials" / "slot-2"
    handle_c = TrialHandle(
        session_id="trial-2",
        trial_dir=str(slot2),
        agent_session_id="agent-c",
    )
    record_c = TrialRecord.create(
        handle_c,
        engine={"release_version": "0.2.0", "environment": {}},
        facts={"scenario_name": "dc_clos"},
    )
    (slot2 / "run.json").unlink()
    with pytest.raises(TrialChanged):
        record_c.update_session(ready=True)
    assert getattr(record_c, "ready", False) is False

    # Even if update_run_json returns False, update_session must raise TrialChanged.
    slot3 = tmp_path / "trials" / "slot-3"
    handle_d = TrialHandle(
        session_id="trial-3",
        trial_dir=str(slot3),
        agent_session_id="agent-d",
    )
    record_d = TrialRecord.create(
        handle_d,
        engine={"release_version": "0.2.0", "environment": {}},
        facts={"scenario_name": "dc_clos"},
    )
    with patch(
        "nika.workflows.benchmark.trial_record.update_run_json", return_value=False
    ):
        with pytest.raises(TrialChanged):
            record_d.update_session(ready=True)


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["silent_handshake", "partial_reply"])
def test_oracle_worker_bounded_reads_timeout_and_reap_child(
    tmp_path: Path, monkeypatch, mode: str
) -> None:
    """P1.15b: silent handshake and partial reply without newline time out and reap."""
    import subprocess
    import sys

    from nika.benchmark_engine.container import EngineContainer
    from nika.engine_protocol import EngineError, TrialHandle
    from nika.workflows.benchmark import engine_lifecycle

    monkeypatch.setattr(engine_lifecycle, "_ORACLE_HANDSHAKE_TIMEOUT_SEC", 0.2)
    monkeypatch.setattr(engine_lifecycle, "_ORACLE_REPLY_GRACE_SEC", 0.2)
    monkeypatch.setattr(engine_lifecycle, "_ORACLE_EXIT_TIMEOUT_SEC", 0.2)

    if mode == "silent_handshake":
        script = "import sys, time; sys.stdin.readline(); time.sleep(10)"
    else:
        script = (
            "import sys, time; sys.stdin.readline(); "
            "print('ready', flush=True); sys.stdin.read(1); "
            "sys.stdout.write('{\"partial'); sys.stdout.flush(); time.sleep(10)"
        )

    children: list[subprocess.Popen] = []
    real_popen = subprocess.Popen

    def fake_popen(_command, **kwargs):
        proc = real_popen([sys.executable, "-IS", "-u", "-c", script], **kwargs)
        children.append(proc)
        return proc

    monkeypatch.setattr(engine_lifecycle.subprocess, "Popen", fake_popen)
    container = EngineContainer(
        "engine", "cid", "image", "sha256:0", "http://127.0.0.1:9999", "secret"
    )
    handle = TrialHandle(session_id="s-oracle", trial_dir=str(tmp_path))
    with pytest.raises(EngineError, match="Timed out waiting for Oracle worker"):
        engine_lifecycle.run_oracle(
            container,
            handle=handle,
            diagnosis_ready=lambda: None,
            task_description="desc",
            access=None,
            check_fault_presence=False,
            model="m",
            max_steps=1,
            reasoning_effort=None,
            stream_output=False,
            timeout_sec=1 if mode == "silent_handshake" else 0.1,
            tool_call_limits=None,
        )
    assert len(children) == 1
    assert children[0].poll() is not None
