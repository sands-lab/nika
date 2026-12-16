import json
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from nika.config import resolve_results_root
from nika.utils.agent_session_id import make_agent_session_id, resolve_agent_session_id
from nika.utils.session_artifacts import (
    FAILURE_NAMES_KEY,
    FRONTEND_TRIAL_RECORD,
    GROUND_TRUTH_FILENAME,
    RUN_FILENAME,
    TRIAL_RECORD_KEY,
    SessionStatus,
    is_finished_session,
    iter_session_dirs,
    order_run_json,
    read_json_record,
    write_json_atomic,
)
from nika.utils.session_index import extract_gt_fields
from nika.utils.session_resolve import (
    load_session_meta_for_close,
    resolve_running_session_id,
)
from nika.utils.session_store import SessionStore

_frontend_trial_record: ContextVar[bool] = ContextVar(
    "nika_frontend_trial_record", default=False
)


@contextmanager
def frontend_trial_record() -> Iterator[None]:
    """Sessions created inside this context leave ``run.json`` to the frontend.

    The benchmark engine deploys a trial's environment inside it.
    """
    token = _frontend_trial_record.set(True)
    try:
        yield
    finally:
        _frontend_trial_record.reset(token)


def creating_frontend_trial() -> bool:
    """True while the engine creates a session for a frontend's trial."""
    return _frontend_trial_record.get()


def frontend_writes_record(session_meta: Mapping[str, Any]) -> bool:
    """True when the frontend, not the session, writes the trial's ``run.json``."""
    return session_meta.get(TRIAL_RECORD_KEY) == FRONTEND_TRIAL_RECORD


class AgentRecord(Protocol):
    @property
    def session_id(self) -> str: ...
    @property
    def session_dir(self) -> str: ...
    @property
    def scenario_name(self) -> str: ...
    @property
    def task_description(self) -> str: ...
    def resolve_agent_session_id(self) -> str: ...
    def deployment(self) -> dict[str, Any]: ...
    def start_session(self, **fields: Any) -> None: ...
    def end_session(self) -> None: ...
    def update_session(self, **values: Any) -> None: ...


class Session:
    # Populated by task assignment or when loading a session with a task.
    task_description: str

    def __init__(self) -> None:
        self.store = SessionStore()

    def init_session(
        self,
        *,
        session_id: str,
        scenario_name: str,
        lab_name: str,
        scenario_topo_size: str | None,
        scenario_params: dict | None = None,
        result_dir: str | Path | None = None,
        session_dir: str | Path | None = None,
        backend: str = "kathara",
        topology_file: str | Path | None = None,
        runtime_workdir: str | Path | None = None,
        metadata: dict[str, Any] | None = None,
        agent_session_id: str | None = None,
    ) -> None:
        self.session_id = session_id
        # Opaque handle for agents (env / MCP / sandbox). Never reuse the
        # human-readable benchmark trial id so case_key shortcuts stay off-agent.
        self.agent_session_id = agent_session_id or make_agent_session_id()
        self.scenario_name = scenario_name
        self.lab_name = lab_name
        self.scenario_topo_size = scenario_topo_size
        self.scenario_params = scenario_params or {}
        self.backend = backend
        self.topology_file = str(topology_file) if topology_file is not None else None
        self.runtime_workdir = (
            str(runtime_workdir) if runtime_workdir is not None else None
        )
        self.metadata = dict(metadata) if metadata else {}
        self.scenario_params.setdefault("backend", backend)
        if self.topology_file:
            self.scenario_params.setdefault("topology_file", self.topology_file)
        if self.runtime_workdir:
            self.scenario_params.setdefault("runtime_workdir", self.runtime_workdir)
        if session_dir is not None:
            self.session_dir = str(Path(session_dir))
        else:
            results_root = resolve_results_root(result_dir)
            self.session_dir = os.path.join(str(results_root), session_id)
        os.makedirs(self.session_dir, exist_ok=True)
        if creating_frontend_trial():
            self.trial_record = FRONTEND_TRIAL_RECORD
        payload = self._metadata()
        try:
            self.store.create_session(payload, exclusive=True)
            self._write_own_run_json(payload)
        except BaseException as exc:
            # Registration spans the runtime document, index and run.json.
            # A failed write need not have installed our document.
            try:
                current = self.store.get_session(session_id)
                if current.get("agent_session_id") == self.agent_session_id:
                    status = "error" if isinstance(exc, Exception) else "aborted"
                    self.store.delete_session(
                        session_id, status=status, expected=payload
                    )
            except FileNotFoundError:
                pass
            except Exception as cleanup:  # noqa: BLE001 - cleanup must not mask original error
                exc.add_note(f"Could not undo registration of {session_id}: {cleanup}")
            raise

    def resolve_agent_session_id(self) -> str:
        """Return the required opaque ID for an agent run."""
        return resolve_agent_session_id(self)

    def load_running_session_by_agent_id(self, agent_session_id: str):
        """Load host metadata for a native agent using its opaque ID."""
        row = self.store.find_by_agent_session_id(agent_session_id)
        if (
            row is None
            or row.get("status") != "running"
            or resolve_agent_session_id(row) != agent_session_id
        ):
            raise ValueError("No running session matches the agent_session_id.")
        self._apply_session_meta(row)
        return self

    def load_running_session(self, session_id: str | None = None):
        try:
            resolved_id = resolve_running_session_id(session_id, store=self.store)
            session_meta = self.store.get_session(resolved_id)
        except FileNotFoundError:
            if not session_id:
                raise
            session_meta = load_session_meta_for_close(session_id)
            if session_meta.get("status") not in (None, "running"):
                raise
        self._apply_session_meta(session_meta)
        return self

    def closed_session_dirs(
        self, result_dir: str | Path | None = None
    ) -> list[tuple[str, Path]]:
        """Find finished sessions, retaining their paths even for copied runs."""
        results_root = resolve_results_root(result_dir)
        candidates: list[tuple[str, Path]] = []
        for session_dir in iter_session_dirs(results_root):
            run_path = session_dir / RUN_FILENAME
            run_meta = json.loads(run_path.read_text(encoding="utf-8"))
            if not is_finished_session(run_meta):
                continue
            sid = run_meta.get("session_id") or session_dir.name
            if self.store.is_running(sid):
                continue
            candidates.append((sid, session_dir))

        if not candidates:
            raise FileNotFoundError(
                f"No closed session found under {results_root}/. "
                "Close a session with `nika session close` first."
            )
        if result_dir is None and len(candidates) > 1:
            raise ValueError(
                "Multiple closed sessions found under results/. Please pass --session_id to select one."
            )
        return candidates

    def load_closed_session(
        self,
        session_id: str | None = None,
        result_dir: str | Path | None = None,
        *,
        session_dir: str | Path | None = None,
    ):
        """Load a finished session from ``{result_dir}/{session_id}/run.json`` for offline eval.

        Pass ``session_dir`` when the caller already knows it (benchmark trials)
        to skip the results-tree lookup.
        """
        if session_id is None:
            session_id, session_dir = self.closed_session_dirs(result_dir)[0]
        if self.store.is_running(session_id):
            raise ValueError(
                f"Session '{session_id}' is still running. Close it with `nika session close` before running eval."
            )

        results_root = resolve_results_root(result_dir)
        session_dir = (
            Path(session_dir)
            if session_dir is not None
            else self._find_closed_session_dir(session_id, result_dir=result_dir)
        )
        run_path = session_dir / RUN_FILENAME
        if not run_path.exists():
            raise FileNotFoundError(
                f"Closed session '{session_id}' not found under {results_root}/. "
                "Close the session with `nika session close` first."
            )

        run_meta = json.loads(run_path.read_text(encoding="utf-8"))
        if not is_finished_session(run_meta):
            raise ValueError(
                f"Session '{session_id}' is not closed. Run `nika session close` before running eval."
            )
        if run_meta.get("session_id", session_id) != session_id:
            raise ValueError(f"Session '{session_id}' does not own {run_path}")
        self._apply_session_meta(run_meta)
        self.session_dir = str(session_dir)
        return self

    def _find_closed_session_dir(
        self,
        session_id: str,
        *,
        result_dir: str | Path | None = None,
    ) -> Path:
        results_root = resolve_results_root(result_dir)
        direct = results_root / session_id
        if (direct / RUN_FILENAME).exists():
            return direct
        # The index knows ``session_dir`` for trial ids with a ``__r<hash>``
        # store suffix; check it before walking the whole results tree.
        row = self.store.index.get_row(session_id)
        if row and row.get("session_dir"):
            indexed = Path(row["session_dir"])
            if (indexed / RUN_FILENAME).exists() and (
                result_dir is None or indexed.is_relative_to(results_root)
            ):
                return indexed
        for session_dir in iter_session_dirs(results_root):
            if session_dir.name == session_id:
                return session_dir
            # Copied benchmark runs have no local index and keep the original
            # session ID (including its result-root suffix) in run.json.
            if session_dir.parent.name == "trials":
                try:
                    meta = json.loads((session_dir / RUN_FILENAME).read_text("utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(meta, dict) and meta.get("session_id") == session_id:
                    return session_dir
        return direct

    def _apply_session_meta(self, session_meta: dict) -> None:
        for key, value in session_meta.items():
            if key == "store":
                continue
            setattr(self, key, value)

    def deployment(self) -> dict[str, Any]:
        return {
            k: v
            for k, v in self._metadata().items()
            if k
            not in {
                "_owner_session_id",
                "_owner_agent_session_id",
                "_owner_created_at",
                "launcher_nonce",
            }
        }

    def _metadata(self) -> dict[str, Any]:
        return {k: v for k, v in vars(self).items() if k != "store"}

    def _write_session(self) -> str:
        if not hasattr(self, "session_id"):
            raise ValueError("Session ID is not set.")
        payload = self._metadata()
        try:
            self.store.update_session(self.session_id, payload)
        except FileNotFoundError:
            # Runtime session doc may have been cleared by another process
            # (e.g. concurrent `nika env run` / session close) while a long
            # sandbox agent run was still in flight. Persist results only.
            pass
        with self.store.mutation_lock():
            self.store._owned_record(self.session_id, payload)
            self._write_own_run_json(payload)
        return self.session_id

    def _write_own_run_json(self, payload: dict) -> None:
        """Mirror the session into ``run.json`` unless the frontend writes it."""
        if getattr(self, "session_dir", None) and not frontend_writes_record(payload):
            self._write_run_json(payload)

    def _write_run_json(self, payload: dict) -> None:
        """Write/update run.json in the session results directory."""
        serializable = order_run_json(
            {
                k: v
                for k, v in payload.items()
                if k not in ("store", "failure_injections", "root_cause_name")
            }
        )
        write_json_atomic(Path(self.session_dir) / RUN_FILENAME, serializable)

    def update_session(
        self, *, failure_names: list[str] | None = None, **values: Any
    ) -> None:
        """Persist one lifecycle transition to the active session and its run."""
        if failure_names is not None:
            values[FAILURE_NAMES_KEY] = failure_names
        self._apply_session_meta(values)
        self._write_session()

    def closed_run_unchanged(self) -> bool:
        """Recheck a loaded snapshot under the store lock before publishing results."""
        current = read_json_record(Path(self.session_dir) / RUN_FILENAME)
        if not current or self.store.is_running(self.session_id):
            return False
        # A copied run keeps its original ID but lives at the caller's path.
        current["session_dir"] = self.session_dir
        return current == self._metadata()

    def update_run_meta(self, **values: Any) -> None:
        """Update ``run.json`` for a closed session (no runtime session document)."""
        self._apply_session_meta(values)
        payload = self._metadata()
        self._write_run_json(payload)
        if hasattr(self, "session_id"):
            self.store.index_closed_run(self.session_id, payload)

    def write_gt(self, gt: dict[str, Any]):
        write_json_atomic(Path(self.session_dir) / GROUND_TRUTH_FILENAME, gt, indent=4)
        if hasattr(self, "session_id"):
            self.store.index.upsert(
                {"session_id": self.session_id, **extract_gt_fields(gt)},
            )

    def clear_session(self, *, status: SessionStatus = "finished"):
        """Persist terminal ``run.json`` status and drop the runtime session doc.

        ``status`` must be a terminal chip value (``finished`` / ``aborted`` /
        ``error``). Callers that close on Ctrl+C or deploy failure must pass
        ``aborted`` / ``error`` so inspect does not show a clean finish.
        """
        if not hasattr(self, "session_id"):
            raise ValueError("Session ID is not set.")
        if status not in {"finished", "aborted", "error"}:
            status = "finished"
        payload = self._metadata()
        try:
            # A crash can leave a running record after run.json is final.
            # A new attempt in the same slot has a different agent handle.
            if status == "finished" and payload.get("session_dir"):
                saved = read_json_record(Path(self.session_dir) / RUN_FILENAME)
                if (
                    saved
                    and saved.get("session_id") == self.session_id
                    and saved.get("agent_session_id") == payload.get("agent_session_id")
                    and saved.get("status") in ("aborted", "error", "finished")
                ):
                    status = saved["status"]
                    if saved.get("end_time"):
                        return
            if status == "finished" and payload.get("status") in ("aborted", "error"):
                status = payload["status"]
            payload["status"] = status
            # Timeout or crash finalization can skip end_session().
            if not payload.get("end_time"):
                self.end_time = payload["end_time"] = datetime.now().isoformat()
            # The same ID and directory can be reused during remote teardown.
            # Verify the agent before publishing, as well as before deletion.
            with self.store.mutation_lock():
                self.store._owned_record(self.session_id, payload)
                self._write_own_run_json(payload)
        finally:
            # The lab has stopped even if its results volume is full.
            self.store.delete_session(self.session_id, status=status, expected=payload)

    def start_session(self, **fields: Any) -> None:
        self.update_session(start_time=datetime.now().isoformat(), **fields)

    def end_session(self) -> None:
        self.update_session(end_time=datetime.now().isoformat())

    def __str__(self) -> str:
        return str(self._metadata())
