from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from nika.utils.session_index import SessionIndex
from nika.utils.session_store import SessionStore

pytestmark = pytest.mark.unit

RUN_FILENAME = "run.json"
GROUND_TRUTH_FILENAME = "ground_truth.json"
EVAL_METRICS_FILENAME = "eval_metrics.json"


def test_parallel_first_writes_preserve_sessions_and_counts(tmp_path):
    db = tmp_path / "sessions.db"
    workers = 4
    gate = Barrier(workers, timeout=10)

    def record(i):
        gate.wait()
        index = SessionIndex(db)
        index.increment_failure_count("shared")
        index.upsert({"session_id": str(i), "created_at": "original"})
        index.upsert({"session_id": str(i), "lab_name": f"lab-{i}"})

    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(record, range(workers)))

    index = SessionIndex(db)
    assert index.get_row("shared")["failure_count"] == workers
    for i in range(workers):
        row = index.get_row(str(i))
        assert (row["created_at"], row["lab_name"]) == ("original", f"lab-{i}")


class SessionIndexTestCase:
    @pytest.fixture(autouse=True)
    def _setup(self, tmp_path) -> None:
        self.results_dir = tmp_path / "results"
        self.results_dir.mkdir()
        self.store = SessionStore(tmp_path / "sessions", tmp_path / "sessions.db")
        self.index = self.store.index

    def _create_session(self, session_id: str = "20260101-120000-abc123") -> None:
        self.store.create_session(
            {
                "session_id": session_id,
                "lab_name": f"bgp__{session_id[-6:]}",
                "scenario_name": "bgp",
                "scenario_topo_size": "s",
                "session_dir": str(self.results_dir / session_id),
                "status": "running",
            }
        )

    def test_failure_injection_increments_count(self) -> None:
        self._create_session()
        self.store.create_failure_injection(
            {
                "session_id": "20260101-120000-abc123",
                "problem_name": "link_down",
                "scenario_name": "bgp",
                "lab_name": "bgp__abc123",
            }
        )
        row = self.index.get_row("20260101-120000-abc123")
        assert row is not None
        assert row["failure_count"] == 1

    def test_purge_and_truncate(self) -> None:
        self._create_session()
        sid = "20260101-120000-abc123"
        assert not self.index.purge(sid, session_dir=str(self.results_dir / "other"))
        assert self.index.purge(sid, session_dir=str(self.results_dir / sid))
        assert self.index.get_row("20260101-120000-abc123") is None
        self._create_session("20260102-120000-def456")
        self.index.truncate()
        assert len(self.index.list_sessions(running_only=False)) == 0

    def test_rebuild_from_results(self) -> None:
        session_id = "20260103-120000-fff999"
        session_dir = self.results_dir / session_id
        session_dir.mkdir()
        run_meta = {
            "session_id": session_id,
            "status": "finished",
            "scenario_name": "bgp",
            "lab_name": "bgp__fff999",
            "agent_type": "mock",
            "problem_names": ["link_down"],
        }
        (session_dir / RUN_FILENAME).write_text(json.dumps(run_meta), encoding="utf-8")
        (session_dir / GROUND_TRUTH_FILENAME).write_text(
            json.dumps(
                {
                    "is_anomaly": True,
                    "root_causes": [
                        {
                            "resource_id": "node/pc1",
                            "fault_type": "link_down",
                        }
                    ],
                    "failure_domain": "link_interface",
                }
            ),
            encoding="utf-8",
        )
        (session_dir / EVAL_METRICS_FILENAME).write_text(
            json.dumps({"detection_score": 1.0, "localization_f1": 1.0, "rca_f1": 1.0}),
            encoding="utf-8",
        )
        count = self.index.rebuild_from_results(self.results_dir)
        assert count == 1
        row = self.index.get_row(session_id)
        assert row is not None
        assert row["status"] == "finished"
        assert row["agent_type"] == "mock"
        assert row["problem_names"] == ["link_down"]
        assert row["failure_domain"] == "link_interface"
        assert row["detection_score"] == 1.0
        assert row["failure_count"] == 1

    def test_rebuild_preserves_aborted_status(self) -> None:
        session_id = "20260103-130000-aborted"
        session_dir = self.results_dir / session_id
        session_dir.mkdir()
        (session_dir / RUN_FILENAME).write_text(
            json.dumps(
                {
                    "session_id": session_id,
                    "status": "aborted",
                    "outcome": "aborted",
                    "scenario_name": "llmd_lab",
                    "end_time": "2026-09-26T14:16:58",
                }
            ),
            encoding="utf-8",
        )
        assert self.index.rebuild_from_results(self.results_dir) == 1
        row = self.index.get_row(session_id)
        assert row is not None
        assert row["status"] == "aborted"

    def test_rebuild_skips_job_result_root(self) -> None:
        job_dir = self.results_dir / "claude"
        (job_dir / "trials").mkdir(parents=True)
        (job_dir / "run.json").write_text(
            json.dumps(
                {
                    "run_id": "abc123",
                    "agent_type": "cli.claude",
                    "benchmark_ref": "nika-bench@0.2.0",
                }
            ),
            encoding="utf-8",
        )
        assert self.index.rebuild_from_results(self.results_dir) == 0
        assert self.index.get_row("claude") is None


def test_session_store_tracks_state_dir_after_import(tmp_path, monkeypatch) -> None:
    from nika.config import ENV_STATE_DIR

    first = tmp_path / "first"
    second = tmp_path / "second"
    monkeypatch.setenv(ENV_STATE_DIR, str(first))
    first_store = SessionStore()
    assert first_store.sessions_dir == first / "runtime" / "sessions"
    assert first_store.index.db_path == first / "runtime" / "sessions.db"

    monkeypatch.setenv(ENV_STATE_DIR, str(second))
    second_store = SessionStore()
    assert second_store.sessions_dir == second / "runtime" / "sessions"
    assert second_store.index.db_path == second / "runtime" / "sessions.db"

    explicit_sessions = tmp_path / "explicit_sessions"
    explicit_db = tmp_path / "explicit.db"
    explicit_store = SessionStore(explicit_sessions, explicit_db)
    assert explicit_store.sessions_dir == explicit_sessions
    assert explicit_store.index.db_path == explicit_db


def test_session_index_closes_connections(tmp_path, monkeypatch) -> None:
    import sqlite3

    connections = []
    connect = sqlite3.connect

    def track(*args, **kwargs):
        conn = connect(*args, **kwargs)
        connections.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", track)
    index = SessionIndex(tmp_path / "sessions.db")
    index.upsert({"session_id": "one"})
    assert index.get_row("one")
    for conn in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")
