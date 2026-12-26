"""The frontend and the engine write separate trial records (#376)."""

import json
from pathlib import Path

import pytest

from nika.audit.trace import load_trial
from nika.benchmark_engine.engine import deployed_environment
from nika.benchmark_engine.protocol import TrialHandle
from nika.execution import session_close as close
from nika.utils import session, session_store
from nika.utils.session import Session, frontend_trial_record
from nika.utils.session_artifacts import RUN_FILENAME, flat_trial_record
from nika.utils.session_index import extract_index_fields
from nika.workflows.benchmark.trial_record import (
    TrialRecord,
    record_failed_start,
    stamp_trial_status,
)
from nika.workflows.benchmark.trials import trial_ready
from nika.workflows.leaderboard.pack import _published_run_record
from nika.workflows.leaderboard.trial_results import _topology_counts

pytestmark = pytest.mark.unit

SESSION_ID = "campus_lan__device_forwarding__t01"
AGENT_ID = "20260101-120000-a-c0ffee"
ENVIRONMENT = {
    "lab_name": "campus_lan",
    "backend": "kathara",
    "scenario_params": {"backend": "kathara", "topology_file": "/srv/topo.yaml"},
    "topology_file": "/srv/topo.yaml",
    "metadata": {
        "topology_counts": {"node_count": 7, "link_count": 8},
        "machine_identities": {"pc1": {"role": "host"}},
        "tap_owner": "nika",
    },
    "validation_results": "validation_results.json",
    "new_engine_key": {"anything": True},
}
FLAT = {"session_id": SESSION_ID, "status": "finished", **ENVIRONMENT}
NESTED = {
    "session_id": SESSION_ID,
    "status": "finished",
    "scenario_name": "campus_lan",
    "engine": {"release_version": "0.2.0", "environment": ENVIRONMENT},
}


@pytest.fixture
def store(tmp_path, monkeypatch):
    store = session_store.SessionStore(tmp_path / "sessions", tmp_path / "sessions.db")
    monkeypatch.setattr(session_store, "SessionStore", lambda: store)
    monkeypatch.setattr(session, "SessionStore", lambda: store)
    monkeypatch.setattr(close, "SessionStore", lambda: store)
    return store


def _run_json(trial_dir: Path) -> dict:
    return json.loads((trial_dir / RUN_FILENAME).read_text(encoding="utf-8"))


def _engine_session(trial_dir: Path) -> Session:
    engine = Session()
    engine.init_session(
        session_id=SESSION_ID,
        scenario_name="campus_lan",
        lab_name="campus_lan",
        scenario_topo_size=None,
        session_dir=trial_dir,
        metadata={"tap_owner": "nika"},
    )
    return engine


def test_engine_session_of_a_trial_never_writes_run_json(store, tmp_path):
    trial_dir = tmp_path / "trial"
    with frontend_trial_record():
        engine = _engine_session(trial_dir)
    engine.update_session(problem_names=["device_forwarding"])
    assert not (trial_dir / RUN_FILENAME).exists()

    record = TrialRecord.create(
        TrialHandle(
            session_id=SESSION_ID,
            trial_dir=str(trial_dir),
            agent_session_id=engine.agent_session_id,
            environment=deployed_environment(store.get_session(SESSION_ID)),
        ),
        engine={"release_version": "0.2.0", "environment": {}},
        facts={"scenario_name": "campus_lan", "ready": False},
    )
    record.update_session(ready=True)
    doc_before = store.get_session(SESSION_ID)

    engine = Session().load_running_session(session_id=SESSION_ID)
    engine.update_session(task_description="Diagnose the network.")
    engine.clear_session(status="finished")

    run = _run_json(trial_dir)
    assert run["ready"] is True
    assert run["agent_session_id"] == engine.agent_session_id
    assert "problem_names" not in run and "task_description" not in run
    assert "ready" not in doc_before


def test_hands_on_session_keeps_writing_run_json(store, tmp_path):
    trial_dir = tmp_path / "hands-on"
    _engine_session(trial_dir).update_session(model="m")
    assert _run_json(trial_dir)["model"] == "m"


def test_trial_record_patches_only_its_keys(store, tmp_path):
    trial_dir = tmp_path / "trial"
    record = TrialRecord.create(
        TrialHandle(session_id=SESSION_ID, trial_dir=str(trial_dir)),
        engine={"environment": {}},
        facts={},
    )
    # Another frontend writer, such as the remote clock offset.
    path = trial_dir / RUN_FILENAME
    path.write_text(json.dumps({**_run_json(trial_dir), "remote_clock_offset_sec": 2}))
    record.start_session()
    record.end_session()
    stamp_trial_status(trial_dir, "aborted")
    stamp_trial_status(trial_dir, "finished")

    run = _run_json(trial_dir)
    assert run["remote_clock_offset_sec"] == 2
    assert run["status"] == "aborted"
    assert run["start_time"] and run["end_time"]
    assert run["engine"] == {"environment": {}}
    assert list(run)[-1] == "engine"
    with pytest.raises(FileNotFoundError):
        store.get_session(SESSION_ID)


def test_failed_start_is_a_retryable_frontend_record(store, tmp_path):
    from nika.workflows.eval.session import TrialChanged

    trial_dir = tmp_path / "trial"
    trial_dir.mkdir()
    record_failed_start(
        TrialHandle(session_id=SESSION_ID, trial_dir=str(trial_dir)),
        {"scenario_name": "campus_lan", "scenario_topo_size": None},
    )
    run = _run_json(trial_dir)
    assert run["status"] == "error" and run["scenario_name"] == "campus_lan"
    assert not trial_ready(trial_dir)
    other = TrialHandle(session_id="competing", trial_dir=str(trial_dir))
    with pytest.raises(TrialChanged):
        record_failed_start(other, {})
    assert _run_json(trial_dir) == run
    # Closing the half-deployed session later keeps the frontend's record.
    meta = close.load_session_meta_for_close(SESSION_ID, session_dir=trial_dir)
    close._clear_session_record(meta, session_id=SESSION_ID, backend="kathara")
    assert _run_json(trial_dir) == run


def test_engine_environment_omits_fault_check_and_ground_truth():
    environment = deployed_environment(
        {
            **ENVIRONMENT,
            "session_id": SESSION_ID,
            "problem_names": ["device_forwarding"],
            "validation_failure_effect": "failure_effect.json",
            "task_description": "x",
        }
    )
    assert "validation_failure_effect" not in environment
    assert "problem_names" not in environment
    assert environment["validation_results"] == "validation_results.json"
    assert environment["lab_name"] == "campus_lan"


@pytest.mark.parametrize("run", [FLAT, NESTED], ids=["flat", "nested"])
def test_display_readers_accept_both_layouts(run, tmp_path):
    assert flat_trial_record(run)["lab_name"] == "campus_lan"
    assert extract_index_fields(run)["lab_name"] == "campus_lan"
    assert _topology_counts(run)["node_count"] == 7
    (tmp_path / RUN_FILENAME).write_text(json.dumps(run))
    assert load_trial(tmp_path).run["backend"] == "kathara"


def test_pack_publishes_only_allowlisted_environment_keys():
    published = _published_run_record(NESTED)["engine"]["environment"]
    assert set(published) == {"lab_name", "backend", "scenario_params", "metadata"}
    assert published["scenario_params"] == {"backend": "kathara"}
    assert set(published["metadata"]) == {"topology_counts", "machine_identities"}
    assert _published_run_record(FLAT) == FLAT


def test_close_fallback_does_not_rewrite_frontend_record(store, tmp_path):
    trial_dir = tmp_path / "trial"
    trial_dir.mkdir()
    (trial_dir / RUN_FILENAME).write_text(json.dumps(NESTED))
    meta = close.load_session_meta_for_close(SESSION_ID, session_dir=trial_dir)
    assert meta["lab_name"] == "campus_lan"
    close._clear_session_record(
        {**meta, "session_dir": str(trial_dir)},
        session_id=SESSION_ID,
        backend="kathara",
        store=store,
    )
    assert _run_json(trial_dir) == NESTED


def test_trial_handle_environment_is_optional():
    handle = TrialHandle.model_validate(
        {"session_id": SESSION_ID, "trial_dir": "/t", "future_field": 1}
    )
    assert handle.environment == {} and handle.agent_session_id is None
    assert handle.model_dump(mode="json") == {
        "session_id": SESSION_ID,
        "trial_dir": "/t",
        "resources": [],
    }
