import json
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any

from nika.config import RESULTS_DIR, resolve_results_root
from nika.utils.agent_session_id import make_agent_session_id, resolve_agent_session_id
from nika.utils.session_artifacts import (
    RUN_FILENAME,
    SessionStatus,
    is_finished_session,
    iter_session_dirs,
    order_run_json,
    write_json_atomic,
)
from nika.utils.session_resolve import resolve_running_session_id
from nika.utils.session_index import extract_gt_fields, extract_index_fields
from nika.utils.session_store import SessionStore


# Session-document key naming who writes the trial's ``run.json``. A benchmark
# trial's frontend writes that file, so engine-side session writes leave it alone.
TRIAL_RECORD_KEY = "trial_record"
FRONTEND_TRIAL_RECORD = "frontend"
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


class Session:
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
    ) -> None:
        self.session_id = session_id
        # Opaque handle for agents (env / MCP / sandbox). Never reuse the
        # human-readable benchmark trial id so case_key shortcuts stay off-agent.
        self.agent_session_id = make_agent_session_id()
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
        owner = (
            {TRIAL_RECORD_KEY: FRONTEND_TRIAL_RECORD}
            if creating_frontend_trial()
            else {}
        )
        self.__dict__.update(owner)
        self.store.create_session(
            {
                **owner,
                "session_id": self.session_id,
                "agent_session_id": self.agent_session_id,
                "lab_name": self.lab_name,
                "scenario_name": self.scenario_name,
                "scenario_topo_size": self.scenario_topo_size,
                "scenario_params": self.scenario_params,
                "session_dir": self.session_dir,
                "status": "running",
                "backend": self.backend,
                "topology_file": self.topology_file,
                "runtime_workdir": self.runtime_workdir,
                "metadata": self.metadata,
            }
        )
        self._write_own_run_json(
            {k: v for k, v in self.__dict__.items() if k != "store"}
        )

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
            from nika.workflows.session.close import load_session_meta_for_close

            session_meta = load_session_meta_for_close(session_id)
            if session_meta.get("status") not in (None, "running"):
                raise
        self._apply_session_meta(session_meta)
        return self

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
        if session_id is not None:
            return self._load_closed_session_from_id(
                session_id, result_dir=result_dir, session_dir=session_dir
            )

        results_root = resolve_results_root(result_dir)
        candidates: list[tuple[float, dict]] = []
        for session_dir in iter_session_dirs(results_root):
            run_path = session_dir / RUN_FILENAME
            run_meta = json.loads(run_path.read_text(encoding="utf-8"))
            if not is_finished_session(run_meta):
                continue
            sid = run_meta.get("session_id") or session_dir.name
            if self._session_is_still_running(sid):
                continue
            candidates.append((run_path.stat().st_mtime, run_meta))

        if not candidates:
            raise FileNotFoundError(
                f"No closed session found under {results_root}/. "
                "Close a session with `nika session close` first."
            )
        if result_dir is None and len(candidates) > 1:
            raise ValueError(
                "Multiple closed sessions found under results/. Please pass --session_id to select one."
            )
        return self._apply_closed_session_meta(candidates[0][1])

    def _session_is_still_running(self, session_id: str) -> bool:
        try:
            return self.store.get_session(session_id).get("status") == "running"
        except FileNotFoundError:
            return False

    def _load_closed_session_from_id(
        self,
        session_id: str,
        *,
        result_dir: str | Path | None = None,
        session_dir: str | Path | None = None,
    ):
        if self._session_is_still_running(session_id):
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
        return self._apply_closed_session_meta(run_meta, session_dir=session_dir)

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

    def _apply_closed_session_meta(
        self, run_meta: dict, *, session_dir: Path | None = None
    ):
        self._apply_session_meta(run_meta)
        resolved_dir = session_dir or Path(RESULTS_DIR) / (
            run_meta.get("session_id") or ""
        )
        self.session_dir = str(resolved_dir)
        return self

    def _write_session(self) -> str:
        if not hasattr(self, "session_id"):
            raise ValueError("Session ID is not set.")
        payload = {k: v for k, v in self.__dict__.items() if k != "store"}
        try:
            self.store.update_session(self.session_id, payload)
        except FileNotFoundError:
            # Runtime session doc may have been cleared by another process
            # (e.g. concurrent `nika env run` / session close) while a long
            # sandbox agent run was still in flight. Persist results only.
            self._write_own_run_json(payload)
            return self.session_id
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

    def update_session(self, key: str, value: Any):
        setattr(self, key, value)
        self._write_session()

    def update_run_meta(self, key: str, value: Any):
        """Update ``run.json`` for a closed session (no runtime session document)."""
        setattr(self, key, value)
        payload = {k: v for k, v in self.__dict__.items() if k != "store"}
        # Drop legacy packaging field if present on older in-memory sessions.
        payload.pop("root_cause_name", None)
        self._write_run_json(payload)
        if hasattr(self, "session_id"):
            fields = extract_index_fields(payload)
            fields["session_id"] = self.session_id
            fields.setdefault("status", "finished")
            self.store.index.upsert(fields)

    def write_gt(self, gt: dict[str, Any]):
        write_json_atomic(Path(self.session_dir) / "ground_truth.json", gt, indent=4)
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
        payload = {k: v for k, v in self.__dict__.items() if k != "store"}
        payload["status"] = status
        # Timeout / crash finalization often skips end_session(); still stamp a
        # wall-clock end so inspect can show Duration for finished trials.
        if not payload.get("end_time"):
            payload["end_time"] = datetime.now().isoformat()
            self.end_time = payload["end_time"]
        self._write_own_run_json(payload)
        self.store.delete_session(self.session_id, status=status)

    def start_session(self):
        self.start_time = datetime.now().isoformat()
        self._write_session()

    def end_session(self):
        self.end_time = datetime.now().isoformat()
        self._write_session()

    def __str__(self) -> str:
        payload = {k: v for k, v in self.__dict__.items() if k != "store"}
        return str(payload)
