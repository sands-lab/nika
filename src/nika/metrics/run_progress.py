"""Active benchmark-run progress under ``runtime/benchmark_runs/``."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nika.config import benchmark_runs_dir
from nika.utils.session_artifacts import (
    is_artifact_id,
    read_json_record,
    write_json_atomic,
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def run_display_name(
    model: str | None, agent_type: str | None, created_at: str | None
) -> str:
    """Human-readable run name, such as ``gpt-5 · cli.codex · 2026-10-26 15:00 UTC``."""
    parts = [str(part) for part in (model, agent_type) if part]
    try:
        when = datetime.fromisoformat(str(created_at)).astimezone(UTC)
    except (TypeError, ValueError):
        when = None
    if when is not None:
        parts.append(f"{when:%Y-%m-%d %H:%M} UTC")
    return " · ".join(parts) or "benchmark run"


def progress_path(run_id: str, *, runs_dir: Path | None = None) -> Path:
    root = Path(runs_dir) if runs_dir is not None else benchmark_runs_dir()
    if not is_artifact_id(run_id):
        raise ValueError("Expected a single run ID")
    path = root / f"{run_id}.json"
    if path.is_symlink():
        raise ValueError(f"Refusing to replace linked progress file: {path}")
    return path


def write_progress(
    run_id: str,
    *,
    result_dir: str | Path,
    status: str = "running",
    total_trials: int = 0,
    completed_trials: int = 0,
    pending_trials: int = 0,
    benchmark_id: str | None = None,
    version: str | None = None,
    agent_type: str | None = None,
    model: str | None = None,
    run_name: str | None = None,
    runs_dir: Path | None = None,
) -> Path:
    """Create or overwrite the progress document for ``run_id``.

    ``pid`` is the orchestrator process, so readers can tell a live run from
    one that stopped without marking itself finished.
    """
    path = progress_path(run_id, runs_dir=runs_dir)
    now = _utc_now_iso()
    payload = {
        "run_id": run_id,
        "result_dir": str(Path(result_dir).resolve()),
        "status": status,
        "total_trials": int(total_trials),
        "completed_trials": int(completed_trials),
        "pending_trials": int(pending_trials),
        "started_at": now,
        "updated_at": now,
        "pid": os.getpid(),
        "benchmark_id": benchmark_id,
        "version": version,
        "agent_type": agent_type,
        "model": model,
        "run_name": run_name or run_display_name(model, agent_type, now),
    }
    write_json_atomic(path, payload, sort_keys=True)
    return path


def update_progress(
    run_id: str,
    *,
    total_trials: int,
    completed_trials: int,
    pending_trials: int,
    status: str = "running",
    result_dir: str | Path | None = None,
    release_meta: dict[str, Any] | None = None,
    runs_dir: Path | None = None,
) -> Path:
    """Refresh trial counts (and optional identity fields) on an existing doc."""
    path = progress_path(run_id, runs_dir=runs_dir)
    existing = read_json_record(path) or {}
    meta = release_meta or {}
    payload = {
        **existing,
        "run_id": run_id,
        "status": status,
        "total_trials": int(total_trials),
        "completed_trials": int(completed_trials),
        "pending_trials": int(pending_trials),
        "updated_at": _utc_now_iso(),
    }
    if result_dir is not None:
        payload["result_dir"] = str(Path(result_dir).resolve())
    for key in ("benchmark_id", "version", "agent_type", "model"):
        if key in meta and meta[key] is not None:
            payload[key] = meta[key]
        elif key not in payload:
            payload[key] = None

    write_json_atomic(path, payload, sort_keys=True)
    return path


def list_progress_docs(*, runs_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return every readable progress document."""
    root = Path(runs_dir) if runs_dir is not None else benchmark_runs_dir()
    docs: list[dict[str, Any]] = []
    for path in sorted(root.glob("*.json")):
        if path.is_symlink():
            continue
        data = read_json_record(path)
        if not data or data.setdefault("run_id", path.stem) != path.stem:
            continue
        result = data.get("result_dir")
        if not isinstance(result, str) or not result or "\x00" in result:
            continue
        counts = (
            data.get(key, 0)
            for key in ("completed_trials", "pending_trials", "total_trials")
        )
        if all(type(count) is int and count >= 0 for count in counts):
            docs.append(data)
    return docs


def is_run_live(doc: dict[str, Any]) -> bool:
    """True while a ``running`` document's orchestrator process still exists."""
    if doc.get("status") != "running":
        return False
    try:
        pid = doc["pid"]
        if isinstance(pid, str) and pid.isdecimal():
            pid = int(pid)
        if type(pid) is not int or pid <= 0:
            return False
        os.kill(pid, 0)
    except (KeyError, TypeError, ValueError, OverflowError, ProcessLookupError):
        return False
    except PermissionError:
        return True
    return True


def annotate_progress(
    run_id: str,
    values: dict[str, Any],
    *,
    runs_dir: Path | None = None,
) -> None:
    """Add ``values`` to an existing progress document; no-op when it is absent."""
    path = progress_path(run_id, runs_dir=runs_dir)
    data = read_json_record(path)
    if data is not None:
        write_json_atomic(path, {**data, **values}, sort_keys=True)
