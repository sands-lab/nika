"""Trial lifecycle stages as ``stage_start`` / ``stage_end`` rows in ``nika.jsonl``.

The benchmark frontend opens a stage around each benchmark engine call
(``setup``, ``prepare``, ``agent``, ``teardown``, ``grade``) so a trial's
rollout time can be split by stage from its published ``nika.jsonl``. Rows use
the same shape as other ``nika.jsonl`` events; ``data`` carries ``stage``,
``span_id``, ``trial_id``, ``run_id``, and ``setup_mode``, and ``stage_end``
adds ``status`` and ``duration_ms``.

A failed stage ends at WARNING level, so readers of the last ERROR row
(``last_session_error``) still see the failure itself.

Rows go to the trial directory given to the trace, not to the logger's bound
session, because the frontend can finalize several trials from one process.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from nika.utils.errors import AgentTimeoutError
from nika.utils.logger import console_events_enabled, event_origin, format_event_line

Stage = Literal["setup", "prepare", "agent", "teardown", "grade"]
StageStatus = Literal["ok", "error", "timeout", "aborted"]
SetupMode = Literal["fresh", "restore"]

EVENTS_FILE = "nika.jsonl"
_write_lock = threading.Lock()


def stage_status(error: BaseException | None) -> StageStatus:
    """``stage_end`` status for a stage that raised *error* (``None``: ok)."""
    if error is None:
        return "ok"
    if isinstance(error, (KeyboardInterrupt, SystemExit)):
        return "aborted"
    if isinstance(error, (TimeoutError, AgentTimeoutError)):
        return "timeout"
    return "error"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _row(
    event: str,
    message: str,
    data: dict[str, Any],
    *,
    timestamp: str,
    level: str = "INFO",
    duration_ms: float | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "timestamp": timestamp,
        "level": level,
        "event": event,
        "message": message,
    }
    if duration_ms is not None:
        row["duration_ms"] = duration_ms
    row["data"] = data
    row.update(event_origin())
    return row


def _echo(rows: list[dict[str, Any]]) -> None:
    if console_events_enabled():
        for row in rows:
            print(format_event_line(row), file=sys.stderr, flush=True)


def _append(
    session_dir: Path, rows: list[dict[str, Any]], *, echo: bool = True
) -> None:
    if not rows:
        return
    try:
        session_dir.mkdir(parents=True, exist_ok=True)
        text = "".join(
            json.dumps(row, ensure_ascii=False, default=str) + "\n" for row in rows
        )
        path = session_dir / EVENTS_FILE
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise OSError(f"not a regular lifecycle file: {path}")
        with _write_lock, path.open("ab") as f:
            if f.tell() and _ends_without_newline(f.name):
                # A killed writer left a partial line; start on a fresh one.
                text = "\n" + text
            f.write(text.encode("utf-8", errors="backslashreplace"))
    except OSError as error:
        print(
            f"WARNING: could not write lifecycle stage rows: {error}", file=sys.stderr
        )
        return
    if echo:
        _echo(rows)


def _ends_without_newline(path: str) -> bool:
    with open(path, "rb") as f:
        f.seek(-1, 2)
        return f.read(1) != b"\n"


def _stage_rows(session_dir: Path) -> Iterator[dict[str, Any]]:
    try:
        path = session_dir / EVENTS_FILE
        if path.is_symlink() or not path.is_file():
            return
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"stage_' not in line:
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(row, dict) and row.get("event") in (
                    "stage_start",
                    "stage_end",
                ):
                    yield row
    except OSError:
        return


def open_stages(session_dir: Path) -> list[dict[str, Any]]:
    """``stage_start`` rows in *session_dir* that have no ``stage_end`` yet."""
    started: dict[str, dict[str, Any]] = {}
    for row in _stage_rows(session_dir):
        data = row.get("data")
        span_id = data.get("span_id") if isinstance(data, dict) else None
        if not isinstance(span_id, str) or not span_id:
            continue
        if row["event"] == "stage_start":
            started[span_id] = row
        else:
            started.pop(span_id, None)
    return list(started.values())


def _end_message(stage: str, status: str) -> str:
    return f"{stage} {'finished' if status == 'ok' else status}"


def close_open_stages(
    session_dir: Path, status: StageStatus, *, error: str | None = None
) -> int:
    """End every open stage in *session_dir*, for a process that cannot.

    The batch runner calls this for a trial worker that hit ``--case-timeout``
    or exited, using wall-clock time for the duration. Returns the count.
    """
    now = datetime.now(UTC)
    rows = []
    for start in open_stages(session_dir):
        data = dict(start.get("data") or {})
        try:
            began = datetime.fromisoformat(str(start.get("timestamp")))
            duration_ms = round((now - began).total_seconds() * 1000, 1)
        except (TypeError, ValueError, OverflowError):
            duration_ms = None
        data["status"] = status
        if error:
            data["error"] = error
        stage = str(data.get("stage"))
        rows.append(
            _row(
                "stage_end",
                _end_message(stage, status),
                data,
                timestamp=now.isoformat(),
                level="WARNING",
                duration_ms=duration_ms,
            )
        )
    _append(session_dir, rows)
    return len(rows)


class LifecycleTrace:
    """Writes one trial's lifecycle stages to its ``nika.jsonl``.

    Rows wait in memory until :meth:`attach` names the trial directory, so a
    stage can start before the engine has created the trial.
    """

    def __init__(
        self,
        *,
        trial_id: str | None,
        run_id: str | None,
        setup_mode: SetupMode,
        session_dir: str | Path | None = None,
    ) -> None:
        self._identity = {
            "trial_id": trial_id,
            "run_id": run_id,
            "setup_mode": setup_mode,
        }
        self._session_dir = Path(session_dir) if session_dir else None
        self._pending: list[dict[str, Any]] = []
        # stage name -> (span_id, perf_counter at start)
        self._open: dict[Stage, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def attach(self, session_dir: str | Path) -> None:
        """Write rows held so far, and later rows, to *session_dir*."""
        with self._lock:
            self._session_dir = Path(session_dir)
            pending, self._pending = self._pending, []
        _append(self._session_dir, pending, echo=False)  # Shown when emitted.

    def _emit(self, row: dict[str, Any]) -> None:
        with self._lock:
            if self._session_dir is None:
                self._pending.append(row)
                _echo([row])
                return
            session_dir = self._session_dir
        _append(session_dir, [row])

    def start(self, stage: Stage) -> None:
        """Open *stage*; a stage that is already open stays as it is."""
        with self._lock:
            if stage in self._open:
                return
            span_id = uuid.uuid4().hex[:16]
            self._open[stage] = (span_id, time.perf_counter())
        data = {"stage": stage, "span_id": span_id, **self._identity}
        self._emit(_row("stage_start", f"{stage} started", data, timestamp=_now()))

    def end(self, stage: Stage, error: BaseException | None = None) -> None:
        """Close *stage* with the status *error* implies; no-op if not open."""
        with self._lock:
            opened = self._open.pop(stage, None)
        if opened is None:
            return
        span_id, started = opened
        resolved = stage_status(error)
        if self._closed_elsewhere(span_id):
            # The batch runner already ended it (case timeout).
            return
        data: dict[str, Any] = {
            "stage": stage,
            "span_id": span_id,
            **self._identity,
            "status": resolved,
        }
        if error is not None:
            data["error"] = f"{type(error).__name__}: {error}"
        self._emit(
            _row(
                "stage_end",
                _end_message(stage, resolved),
                data,
                timestamp=_now(),
                level="INFO" if resolved == "ok" else "WARNING",
                duration_ms=round((time.perf_counter() - started) * 1000, 1),
            )
        )

    def end_all(self, error: BaseException | None) -> None:
        """Close every open stage, latest first, as *error* implies."""
        for stage in reversed(list(self._open)):
            self.end(stage, error)

    def _closed_elsewhere(self, span_id: str) -> bool:
        if self._session_dir is None:
            return False
        return any(
            row["event"] == "stage_end"
            and (row.get("data") or {}).get("span_id") == span_id
            for row in _stage_rows(self._session_dir)
        )

    @contextmanager
    def stage(self, stage: Stage) -> Iterator[None]:
        """Open *stage* for the ``with`` block and close it with its outcome."""
        self.start(stage)
        try:
            yield
        except BaseException as error:
            self.end(stage, error)
            raise
        self.end(stage)


def run_id_of(release_meta: dict[str, Any] | None) -> str | None:
    """The benchmark run id a trial belongs to, from the runner's job metadata."""
    meta = release_meta or {}
    run_id = meta.get("run_id")
    return str(run_id) if run_id else None
