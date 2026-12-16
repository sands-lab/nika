"""Resolve runtime session ids for CLI commands and workflows."""

from __future__ import annotations

import json
from pathlib import Path

from nika.config import resolve_results_root
from nika.utils.session_artifacts import (
    ENGINE_RECORD_KEY,
    FRONTEND_TRIAL_RECORD,
    RUN_FILENAME,
    TRIAL_RECORD_KEY,
    flat_trial_record,
)
from nika.utils.session_store import SessionStore


def resolve_session_id(
    session_id: str | None = None,
    *,
    store: SessionStore | None = None,
) -> str:
    """Return a runtime session id, auto-selecting when ``session_id`` is omitted."""
    session_store = store or SessionStore()
    if session_id is not None:
        session_store.get_session(session_id)
        return session_id
    return session_store.get_unique_running_session()["session_id"]


def resolve_running_session_id(
    session_id: str | None = None,
    *,
    store: SessionStore | None = None,
) -> str:
    """Return a running session id, auto-selecting when ``session_id`` is omitted."""
    session_store = store or SessionStore()
    if session_id is not None:
        meta = session_store.get_session(session_id)
        if meta.get("status") != "running":
            raise ValueError(f"Session '{session_id}' is not running.")
        return session_id
    return session_store.get_unique_running_session()["session_id"]


class TrialAbsent(FileNotFoundError):
    """No session document, index row or trial record exists."""


def read_close_record(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if (
        not isinstance(data, dict)
        or not (
            data.get("session_id")
            or data.get("scenario_name")
            or (
                ENGINE_RECORD_KEY in data
                and data.get("status") in ("running", "finished", "aborted", "error")
            )
        )
        or any(
            key in data and (not isinstance(data[key], str) or not data[key].strip())
            for key in ("session_id", "scenario_name", "session_dir")
        )
        or (
            data.get("agent_session_id") is not None
            and not isinstance(data["agent_session_id"], str)
        )
        or (ENGINE_RECORD_KEY in data and not isinstance(data[ENGINE_RECORD_KEY], dict))
    ):
        raise ValueError(f"Invalid session record at {path}")
    return data


def load_session_meta_for_close(
    session_id: str,
    *,
    session_dir: str | Path | None = None,
    store: SessionStore | None = None,
) -> dict:
    """Recover a crashed session, limiting explicit lookups to the named slot."""
    session_store = store or SessionStore()
    try:
        runtime = session_store.get_session(session_id)
    except FileNotFoundError:
        runtime = None

    if session_dir:
        slot = Path(session_dir)
        record = runtime or session_store.index.get_row(session_id)
        if (
            record
            and record.get("session_dir")
            and Path(record["session_dir"]).resolve() != slot.resolve()
        ):
            raise ValueError(f"Session {session_id} belongs to another directory")
        if runtime:
            return runtime
        candidates = [slot]
    else:
        if runtime:
            return runtime
        record = session_store.index.get_row(session_id)
        candidates = (
            [Path(record["session_dir"])]
            if record and record.get("session_dir")
            else []
        )
        candidates.append(resolve_results_root() / session_id)

    for candidate in candidates:
        if run_meta := read_close_record(candidate / RUN_FILENAME):
            if run_meta.get("session_id", session_id) != session_id:
                raise ValueError("Trial belongs to another session")
            if ENGINE_RECORD_KEY in run_meta:
                # The frontend's trial record: closing must not rewrite it.
                run_meta = {
                    **flat_trial_record(run_meta),
                    TRIAL_RECORD_KEY: FRONTEND_TRIAL_RECORD,
                }
            run_meta.setdefault("session_id", session_id)
            run_meta.setdefault("session_dir", str(candidate))
            return run_meta
    if record:
        return record
    raise TrialAbsent(
        f"Session '{session_id}' not found (no runtime document or run.json)."
    )
