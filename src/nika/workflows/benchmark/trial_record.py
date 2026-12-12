"""A benchmark trial's ``run.json``, written only by the frontend.

The engine keeps its own record in its session document and reports what the
frontend needs through its replies. The frontend writes its own facts at the
top level of ``run.json``, copies typed reply fields there, and stores the
engine's identity and its ``TrialHandle.environment`` under ``engine``.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from nika.benchmark_engine.protocol import API_VERSION, LifecycleProtocol, TrialHandle
from nika.utils.session import Session
from nika.utils.session_artifacts import (
    ENGINE_RECORD_KEY,
    RUN_FILENAME,
    order_run_json,
    update_run_json,
    write_json_atomic,
)


def engine_record(
    engine: LifecycleProtocol, handle: TrialHandle, release: str | None
) -> dict[str, Any]:
    """The ``engine`` block of a trial's ``run.json``."""
    description = engine.describe(release)
    return {
        "release_id": description.release_id,
        "release_version": description.release_version,
        "engine_commit": description.engine_commit,
        "api_version": API_VERSION,
        "environment": dict(handle.environment),
    }


def _write_record(
    handle: TrialHandle, facts: dict[str, Any], **values: Any
) -> dict[str, Any]:
    record = {
        "session_id": handle.session_id,
        "agent_session_id": handle.agent_session_id,
        "benchmark_fingerprint": handle.benchmark_fingerprint,
        **facts,
        "ready": False,
        "session_dir": str(handle.trial_path),
        "created_at": datetime.now().isoformat(),
        **values,
    }
    record = {key: value for key, value in record.items() if value is not None}
    write_json_atomic(handle.trial_path / RUN_FILENAME, order_run_json(record))
    return record


class TrialRecord(Session):
    """The frontend's ``run.json`` of one running benchmark trial.

    It behaves like the ``Session`` that ``start_agent`` stamps, but each
    update patches only its own key in ``run.json`` and never touches the
    engine's session document.
    """

    @classmethod
    def create(
        cls, handle: TrialHandle, *, engine: dict[str, Any], facts: dict[str, Any]
    ) -> TrialRecord:
        """Start the trial's ``run.json`` from the engine's trial handle."""
        values = _write_record(
            handle, facts, status="running", **{ENGINE_RECORD_KEY: engine}
        )
        record = cls()
        record._apply_session_meta(values)
        return record

    def update_session(self, key: str, value: Any) -> None:
        setattr(self, key, value)
        update_run_json(self.session_dir, lambda run: run.update({key: value}))

    def start_session(self) -> None:
        self.update_session("start_time", datetime.now().isoformat())

    def end_session(self) -> None:
        self.update_session("end_time", datetime.now().isoformat())

    def _write_session(self) -> str:
        raise NotImplementedError("TrialRecord writes one key at a time")


def record_failed_start(handle: TrialHandle, facts: dict[str, Any]) -> None:
    """Record a trial whose environment never came up, for resume and inspect."""
    _write_record(
        handle,
        facts,
        status="error",
        outcome="error",
        end_time=datetime.now().isoformat(),
        **{ENGINE_RECORD_KEY: {"environment": {}}},
    )


def stamp_trial_status(trial_dir: str | Path, status: str) -> None:
    """Record the final session status after the engine stopped the trial.

    Records that the frontend did not write, such as hands-on sessions and
    older trials, are left to their session.
    """
    path = Path(trial_dir) / RUN_FILENAME
    try:
        run = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(run, dict) or ENGINE_RECORD_KEY not in run:
        return
    run["status"] = status
    run["end_time"] = run.get("end_time") or datetime.now().isoformat()
    write_json_atomic(path, order_run_json(run))


def stop_trial(
    engine: LifecycleProtocol, handle: TrialHandle, *, status: str = "finished"
) -> None:
    """Stop the trial on its engine, then record its final status.

    A trial the engine already removed still gets its status.
    """
    try:
        engine.stop_trial(handle, status=status)
    except FileNotFoundError:
        stamp_trial_status(handle.trial_path, status)
        raise
    stamp_trial_status(handle.trial_path, status)
