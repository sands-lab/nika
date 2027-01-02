"""SQLite index for session state summaries.

Runtime session details remain in JSON files; this module provides fast
listing and status tracking for ``nika session ps`` and related queries.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Mapping
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nika.config import RESULTS_DIR, sessions_db
from nika.utils.session_artifacts import (
    EVAL_METRICS_FILENAME,
    FAILURE_NAMES_KEY,
    GROUND_TRUTH_FILENAME,
    LLM_JUDGE_FILENAME,
    RUN_FILENAME,
    flat_trial_record,
    is_job_run_dir,
    iter_session_dirs,
    normalize_session_status,
)

_DB_TIMEOUT = 30.0
_JSON_LIST_FIELDS = frozenset({FAILURE_NAMES_KEY})

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'running',
    lab_name TEXT,
    scenario_name TEXT,
    scenario_topo_size TEXT,
    session_dir TEXT,
    problem_names TEXT,
    failure_domain TEXT,
    failure_count INTEGER DEFAULT 0,
    agent_type TEXT,
    llm_provider TEXT,
    model TEXT,
    reasoning_effort TEXT,
    start_time TEXT,
    end_time TEXT,
    detection_score REAL,
    localization_f1 REAL,
    rca_f1 REAL,
    in_tokens INTEGER,
    out_tokens INTEGER,
    steps INTEGER,
    tool_calls INTEGER,
    tool_errors INTEGER,
    llm_judge_overall_score REAL,
    created_at TEXT,
    updated_at TEXT
)
"""

_UPSERT_COLUMNS = (
    "session_id",
    "status",
    "lab_name",
    "scenario_name",
    "scenario_topo_size",
    "session_dir",
    FAILURE_NAMES_KEY,
    "failure_domain",
    "failure_count",
    "agent_type",
    "llm_provider",
    "model",
    "reasoning_effort",
    "start_time",
    "end_time",
    "detection_score",
    "localization_f1",
    "rca_f1",
    "in_tokens",
    "out_tokens",
    "steps",
    "tool_calls",
    "tool_errors",
    "llm_judge_overall_score",
    "created_at",
    "updated_at",
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _json_dumps(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


def _json_loads(value: str | None) -> Any:
    if value is None:
        return None
    return json.loads(value)


def extract_index_fields(doc: Mapping[str, Any]) -> dict[str, Any]:
    """Extract index-relevant fields from a session document or run.json."""
    doc = flat_trial_record(dict(doc))
    failure_injections = doc.get("failure_injections")
    failure_count = doc.get("failure_count")
    if failure_count is None and failure_injections is not None:
        failure_count = len(failure_injections)

    fields: dict[str, Any] = {
        "session_id": doc.get("session_id"),
        "status": doc.get("status", "running"),
        "lab_name": doc.get("lab_name"),
        "scenario_name": doc.get("scenario_name"),
        "scenario_topo_size": doc.get("scenario_topo_size"),
        "session_dir": doc.get("session_dir"),
        FAILURE_NAMES_KEY: doc.get(FAILURE_NAMES_KEY),
        "failure_domain": doc.get("failure_domain"),
        "failure_count": failure_count if failure_count is not None else 0,
        "agent_type": doc.get("agent_type"),
        "llm_provider": doc.get("llm_provider"),
        "model": doc.get("model"),
        "reasoning_effort": doc.get("reasoning_effort"),
        "start_time": doc.get("start_time"),
        "end_time": doc.get("end_time"),
        "created_at": doc.get("created_at"),
        "updated_at": doc.get("updated_at"),
    }

    eval_metrics = doc.get("eval_metrics")
    if isinstance(eval_metrics, dict):
        fields.update(extract_eval_fields(eval_metrics))

    llm_judge = doc.get("llm_judge")
    if isinstance(llm_judge, dict):
        fields.update(extract_eval_fields({}, llm_judge))

    return {
        k: v
        for k, v in fields.items()
        if v is not None or k in ("failure_count", "session_id", "status")
    }


def extract_eval_fields(
    metrics: Mapping[str, Any] | None = None,
    judge: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract eval score fields for the index."""
    fields: dict[str, Any] = {}
    if metrics:
        for key in (
            "detection_score",
            "localization_f1",
            "rca_f1",
            "in_tokens",
            "out_tokens",
            "steps",
            "tool_calls",
            "tool_errors",
        ):
            if key in metrics:
                fields[key] = metrics[key]
    if judge and "overall_score" in judge:
        fields["llm_judge_overall_score"] = judge["overall_score"]
    return fields


def extract_gt_fields(gt: Mapping[str, Any]) -> dict[str, Any]:
    """Extract ground-truth fields for the index from taxonomy metadata."""
    fields: dict[str, Any] = {}
    failure_domain = gt.get("failure_domain")
    if failure_domain:
        fields["failure_domain"] = failure_domain
    return fields


class SessionIndex:
    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path or sessions_db())
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        self._maybe_rebuild()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=_DB_TIMEOUT)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn, conn:
            # WAL persists across connections. A simultaneous first opener can
            # get SQLITE_BUSY here even with sqlite's busy timeout configured.
            deadline = time.monotonic() + _DB_TIMEOUT
            while True:
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                    break
                except sqlite3.OperationalError as exc:
                    if (
                        exc.sqlite_errorcode != sqlite3.SQLITE_BUSY
                        or time.monotonic() >= deadline
                    ):
                        raise
                    time.sleep(0.01)
            conn.execute(_CREATE_TABLE_SQL)

    def _maybe_rebuild(self) -> None:
        if self.db_path.resolve() != sessions_db().resolve():
            return
        with closing(self._connect()) as conn, conn:
            count = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        if count == 0:
            self.rebuild_from_results()

    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        for field in _JSON_LIST_FIELDS:
            if field in data and data[field] is not None:
                data[field] = _json_loads(data[field])
        return data

    def upsert(self, fields: Mapping[str, Any]) -> None:
        session_id = fields.get("session_id")
        if not session_id:
            raise ValueError("session_id is required for index upsert")

        now = _now_iso()
        payload = {"created_at": now, "updated_at": now, **fields}
        columns = [c for c in _UPSERT_COLUMNS if c in payload]
        values = []
        for col in columns:
            value = payload[col]
            if col in _JSON_LIST_FIELDS or isinstance(value, list):
                value = _json_dumps(value)
            values.append(value)

        # The default creation time applies only to inserts.
        updates = ", ".join(
            f"{c}=excluded.{c}"
            for c in columns
            if c != "session_id" and (c != "created_at" or c in fields)
        )
        with closing(self._connect()) as conn, conn:
            conn.execute(
                f"""
                INSERT INTO sessions ({", ".join(columns)})
                VALUES ({", ".join("?" for _ in columns)})
                ON CONFLICT(session_id) DO UPDATE SET {updates}
                """,
                values,
            )

    def upsert_from_doc(self, doc: Mapping[str, Any]) -> None:
        self.upsert(extract_index_fields(doc))

    def increment_failure_count(self, session_id: str) -> None:
        if not session_id:
            raise ValueError("session_id is required for index upsert")
        now = _now_iso()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO sessions (session_id, failure_count, created_at, updated_at)
                VALUES (?, 1, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    failure_count = failure_count + 1, updated_at = excluded.updated_at
                """,
                (session_id, now, now),
            )

    def mark_finished(
        self,
        session_id: str,
        *,
        doc: Mapping[str, Any] | None = None,
        status: str = "finished",
    ) -> None:
        if status not in {"finished", "aborted", "error"}:
            status = "finished"
        if doc is None:
            # Closing an orphan from run.json must not create a pathless index row.
            with closing(self._connect()) as conn, conn:
                conn.execute(
                    "UPDATE sessions SET status = ?, updated_at = ? WHERE session_id = ?",
                    (status, _now_iso(), session_id),
                )
            return
        self.upsert(
            {**extract_index_fields(doc), "session_id": session_id, "status": status}
        )

    def purge(self, session_id: str, *, session_dir: str | None) -> bool:
        """Delete only the record whose directory the caller verified."""
        with closing(self._connect()) as conn, conn:
            return (
                conn.execute(
                    "DELETE FROM sessions WHERE session_id = ? AND session_dir IS ?",
                    (session_id, session_dir),
                ).rowcount
                == 1
            )

    def truncate(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM sessions")

    def get_row(self, session_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                f"SELECT {', '.join(_UPSERT_COLUMNS)} FROM sessions "
                "WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_dict(row)

    def list_sessions(self, *, running_only: bool = True) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn, conn:
            if running_only:
                rows = conn.execute(
                    f"""
                    SELECT {", ".join(_UPSERT_COLUMNS)} FROM sessions
                    WHERE status = 'running'
                    ORDER BY updated_at DESC
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT {", ".join(_UPSERT_COLUMNS)} FROM sessions
                    ORDER BY updated_at DESC
                    """
                ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def rebuild_from_results(self, results_dir: str | Path | None = None) -> int:
        """Rebuild index rows from ``results/*/run.json`` artifacts."""
        count = 0
        for session_dir in iter_session_dirs(results_dir or RESULTS_DIR):
            if is_job_run_dir(session_dir):
                continue
            run_path = session_dir / RUN_FILENAME
            if not run_path.exists():
                continue
            try:
                run_meta = json.loads(run_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(run_meta, dict):
                continue
            # Job metadata reuses run.json but has no lab scenario; never index
            # it as a running session (basename would become session_id).
            if not run_meta.get("scenario_name") and (
                run_meta.get("run_id") or run_meta.get("benchmark_ref")
            ):
                continue

            sid = run_meta.get("session_id") or session_dir.name
            fields = extract_index_fields(run_meta)
            fields["session_id"] = sid
            fields["session_dir"] = str(session_dir)
            fields["status"] = normalize_session_status(run_meta)

            gt_path = session_dir / GROUND_TRUTH_FILENAME
            if gt_path.exists():
                try:
                    gt = json.loads(gt_path.read_text(encoding="utf-8"))
                    fields.update(extract_gt_fields(gt))
                except (json.JSONDecodeError, OSError):
                    pass

            metrics_path = session_dir / EVAL_METRICS_FILENAME
            if metrics_path.exists():
                try:
                    metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
                    fields.update(extract_eval_fields(metrics))
                except (json.JSONDecodeError, OSError):
                    pass

            judge_path = session_dir / LLM_JUDGE_FILENAME
            if judge_path.exists():
                try:
                    judge = json.loads(judge_path.read_text(encoding="utf-8"))
                    fields.update(extract_eval_fields({}, judge))
                except (json.JSONDecodeError, OSError):
                    pass

            if fields.get("failure_count", 0) == 0:
                failure_names = fields.get(FAILURE_NAMES_KEY) or run_meta.get(
                    FAILURE_NAMES_KEY
                )
                if isinstance(failure_names, list):
                    from nika.utils.session_artifacts import HEALTHY_FAILURE

                    faults = [p for p in failure_names if str(p) != HEALTHY_FAILURE]
                    if faults:
                        fields["failure_count"] = len(faults)

            self.upsert(fields)
            count += 1
        return count
