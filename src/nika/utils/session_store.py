"""File-based session store with SQLite state index.

Each running session is persisted as ``runtime/sessions/{session_id}.json``.
Failure injection records are stored inline under the ``failure_injections``
list field of the same document. A SQLite index at ``runtime/sessions.db``
tracks session state summaries for fast listing via ``nika session ps``.
"""

import hashlib
import json
import logging
import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nika import config as _nika_config
from nika.utils.locks import host_file_lock
from nika.utils.session_artifacts import session_mutation_lock, write_json_atomic
from nika.utils.session_index import SessionIndex, _now_iso, extract_index_fields

launcher_nonce: ContextVar[str | None] = ContextVar("launcher_nonce", default=None)
_acquired: ContextVar[dict | None] = ContextVar("registration", default=None)
_closing: ContextVar[tuple[Path, str] | None] = ContextVar("closing", default=None)


@contextmanager
def capture_registration():
    registration = {}
    parent = _acquired.get()
    token = _acquired.set(registration)
    try:
        yield registration
        if parent is not None and registration:
            parent.update(registration)
    finally:
        _acquired.reset(token)


class SessionStore:
    def __init__(
        self,
        sessions_dir: str | Path | None = None,
        db_path: str | Path | None = None,
    ) -> None:
        resolved_sessions_dir = (
            _nika_config.sessions_dir() if sessions_dir is None else Path(sessions_dir)
        )
        resolved_db_path = (
            _nika_config.sessions_db() if db_path is None else Path(db_path)
        )
        self.sessions_dir = resolved_sessions_dir
        os.makedirs(self.sessions_dir, exist_ok=True)
        self.index = SessionIndex(resolved_db_path)

    @contextmanager
    def generation_guard(self, session_id: str, *, register: bool = False):
        key = (self.sessions_dir, session_id)
        if not register and _closing.get() == key:
            yield
            return
        path = (
            self.sessions_dir
            / ".claims"
            / hashlib.sha256(session_id.encode()).hexdigest()
        )
        with host_file_lock(path, blocking=False):
            token = _closing.set(key)
            try:
                yield
            finally:
                _closing.reset(token)

    def mutation_lock(self) -> AbstractContextManager[None]:
        """Serialize session registration, read-modify-write and slot removal."""
        return session_mutation_lock(self.sessions_dir)

    def _path(self, session_id: str) -> Path:
        return Path(self.sessions_dir) / f"{session_id}.json"

    def get_session(self, session_id: str) -> dict[str, Any]:
        path = self._path(session_id)
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("session_id") != session_id:
            raise ValueError("Malformed runtime session")
        return data

    def is_running(self, session_id: str) -> bool:
        try:
            return self.get_session(session_id).get("status") == "running"
        except FileNotFoundError:
            return False

    def index_closed_run(self, session_id: str, payload: Mapping[str, Any]) -> None:
        """Refresh the index from the saved result without rewriting the run."""
        self.index.upsert({**extract_index_fields(payload), "session_id": session_id})

    def _write(self, data: dict[str, Any], *, exclusive: bool = False) -> None:
        write_json_atomic(
            self._path(data["session_id"]),
            data,
            ensure_ascii=False,
            exclusive=exclusive,
        )

    def create_session(
        self, values: Mapping[str, Any], *, exclusive: bool = False
    ) -> None:
        with self.generation_guard(values["session_id"], register=True):
            self._register(values, exclusive=exclusive)

    @contextmanager
    def reserve_registration(
        self, session_id: str
    ) -> Iterator[Callable[[Mapping[str, Any]], None]]:
        """Reserve a free ID while a restored lab moves its files and bindings."""
        with self.generation_guard(session_id, register=True):
            if self._path(session_id).exists():
                raise ValueError(f"Session '{session_id}' already exists.")

            def register(values: Mapping[str, Any]) -> None:
                if values["session_id"] != session_id:
                    raise ValueError("Registration does not match the reserved session")
                self._register(values, exclusive=True)

            yield register

    def _register(self, values: Mapping[str, Any], *, exclusive: bool) -> None:
        data = dict(values)
        if nonce := launcher_nonce.get():
            data["launcher_nonce"] = nonce
        data.setdefault("status", "running")
        now = _now_iso()
        data.setdefault("created_at", now)
        data.setdefault("updated_at", now)
        data.setdefault("failure_injections", [])
        with self.mutation_lock():
            self._write(data, exclusive=exclusive)
            claim = _acquired.get()
            if claim is not None:
                claim.update(data)
            self.index.upsert_from_doc(data)

    def replace_session(self, data: dict[str, Any]) -> None:
        """Save a full session document. The caller holds ``mutation_lock``."""
        data["updated_at"] = _now_iso()
        self._write(data)
        self.index.upsert_from_doc(data)

    def update_session(self, session_id: str, values: Mapping[str, Any]) -> None:
        with self.mutation_lock():
            # A complete payload from a previous agent is stale after ID reuse.
            # A partial remote sync may explicitly set the local results path.
            data = self._owned_record(
                session_id, values if "session_id" in values else None
            )
            if data is None:
                raise FileNotFoundError(f"Session '{session_id}' not found.")
            data.update(
                {
                    k: v
                    for k, v in values.items()
                    if k not in {"failure_injections", "session_id"}
                }
            )
            data["updated_at"] = _now_iso()
            self._write(data)
            self.index.upsert_from_doc(data)

    def find_by_agent_session_id(self, agent_session_id: str) -> dict[str, Any] | None:
        """Return the session document keyed by opaque agent handle, if any.

        Used when MCP tools see ``NIKA_SESSION_ID`` / header values that are the
        agent-facing id, but SessionStore files are named by the canonical trial
        id. Prefer the gateway registry; this is a durable disk fallback so
        concurrent sessions do not fail with a false ``Session not found``.
        """
        needle = (agent_session_id or "").strip()
        if not needle:
            return None
        for candidate in self.sessions_dir.glob("*.json"):
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            host_id = str(data.get("session_id") or "").strip()
            if (
                host_id
                and host_id != needle
                and str(data.get("agent_session_id") or "").strip() == needle
            ):
                return data
        return None

    def _owned_record(
        self, session_id: str, expected: Mapping[str, Any] | None
    ) -> dict | None:
        """Check ownership under the mutation lock before changing a record."""
        try:
            doc = self.get_session(session_id)
        except FileNotFoundError:
            doc = None
        if expected is not None:
            current = doc or self.index.get_row(session_id)
            if doc is None and expected.get("session_dir"):
                path = Path(expected["session_dir"]) / "run.json"
                try:
                    saved = json.loads(path.read_text("utf-8"))
                except FileNotFoundError:
                    saved = None
                if saved is not None and any(
                    saved.get(k) != expected.get(k)
                    for k in ("session_id", "agent_session_id", "created_at")
                ):
                    raise ValueError(f"Session {session_id} belongs to another attempt")
                if (
                    saved is None
                    and current
                    and expected.get("created_at")
                    and current.get("created_at") != expected["created_at"]
                ):
                    raise ValueError("Session index belongs to another attempt")
            if doc and expected.get("remote") and not doc.get("remote"):
                raise ValueError("Mirror replaced")
            if current:
                directory = expected.get("session_dir")
                if directory and (
                    not current.get("session_dir")
                    or Path(current["session_dir"]).resolve()
                    != Path(directory).resolve()
                ):
                    raise ValueError(
                        f"Session {session_id} belongs to another directory"
                    )
                if (
                    doc
                    and expected.get("agent_session_id")
                    and doc.get("agent_session_id") != expected["agent_session_id"]
                ):
                    raise ValueError(f"Session {session_id} belongs to another agent")
        return doc

    def delete_session(
        self,
        session_id: str,
        *,
        status: str = "finished",
        expected: Mapping[str, Any] | None = None,
    ) -> None:
        """Finish the index entry before releasing the ID for another registration."""
        with self.mutation_lock():
            doc = self._owned_record(session_id, expected)
            self.index.mark_finished(session_id, doc=doc, status=status)
            if doc is not None:
                self._path(session_id).unlink()

    def list_running_sessions(self) -> list[dict[str, Any]]:
        return self.index.list_sessions(running_only=True)

    def list_all_sessions(self) -> list[dict[str, Any]]:
        return self.index.list_sessions(running_only=False)

    def get_unique_running_session(self) -> dict[str, Any]:
        rows = self.list_running_sessions()
        if not rows:
            raise FileNotFoundError(
                "No running session found. Run `nika env run <scenario>` first."
            )
        if len(rows) > 1:
            raise ValueError(
                "Multiple running sessions found. Please pass --session_id to select one."
            )
        return rows[0]

    def create_failure_injection(self, values: Mapping[str, Any]) -> int:
        """Append a failure injection record; return its index in the list."""
        session_id = values["session_id"]
        with self.mutation_lock():
            data = self.get_session(session_id)
            injections = data.setdefault("failure_injections", [])
            now = _now_iso()
            injections.append(
                {"status": "pending", "created_at": now, **values, "updated_at": now}
            )
            data["updated_at"] = now
            self._write(data)
            self.index.increment_failure_count(session_id)
            return len(injections) - 1

    def update_failure_injection(
        self, session_id: str, failure_idx: int, values: Mapping[str, Any]
    ) -> None:
        """Update the failure injection at ``failure_idx`` within ``session_id``."""
        with self.mutation_lock():
            data = self.get_session(session_id)
            injections = data.get("failure_injections", [])
            if not 0 <= failure_idx < len(injections):
                raise FileNotFoundError(
                    f"Failure injection index {failure_idx} not found in session '{session_id}'."
                )
            data["updated_at"] = _now_iso()
            injections[failure_idx].update(values)
            injections[failure_idx]["updated_at"] = data["updated_at"]
            self._write(data)

    def list_failure_injections(
        self,
        *,
        session_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        if session_id is not None:
            injections = list(
                self.get_session(session_id).get("failure_injections", [])
            )
        else:
            injections = []
            for path in Path(self.sessions_dir).glob("*.json"):
                try:
                    record = self.get_session(path.stem)
                    rows = record.get("failure_injections", [])
                    if not isinstance(rows, list) or not all(
                        isinstance(r, dict) for r in rows
                    ):
                        raise ValueError("Invalid failure injection list")
                    injections.extend(rows)
                except (OSError, ValueError, AttributeError):
                    logging.getLogger(__name__).debug(
                        "Skipping unreadable session %s", path.name, exc_info=True
                    )
        if status is not None:
            injections = [r for r in injections if r.get("status") == status]
        return sorted(injections, key=lambda r: r.get("created_at", ""), reverse=True)

    def mark_session_failures_ended(
        self, session_id: str, *, expected: Mapping[str, Any]
    ) -> int:
        with self.mutation_lock():
            data = self._owned_record(session_id, expected)
            if data is None:
                return 0
            pending = [
                r
                for r in data.get("failure_injections", [])
                if r.get("status") != "ended"
            ]
            if pending:
                now = datetime.now(UTC)
                data["updated_at"] = now.isoformat()
                for record in pending:
                    record.update(
                        status="ended",
                        end_time=now.timestamp(),
                        updated_at=data["updated_at"],
                    )
                self._write(data)
            return len(pending)
