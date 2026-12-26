"""A benchmark trial's ``run.json``, written only by the frontend.

The engine keeps its own record in its session document and reports what the
frontend needs through its replies. The frontend writes its own facts at the
top level of ``run.json``, copies typed reply fields there, and stores the
engine's identity and its ``TrialHandle.environment`` under ``engine``.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any

from agent.runtime.contract import MESSAGES_FILENAME
from nika.engine_protocol import (
    API_VERSION,
    LifecycleProtocol,
    TrialHandle,
    TrialStopStatus,
)
from nika.utils.lifecycle import close_open_stages
from nika.utils.session import Session
from nika.utils.session_artifacts import (
    ENGINE_RECORD_KEY,
    RUN_FILENAME,
    order_run_json,
    read_json_record,
    update_run_json,
    write_json_atomic,
)
from nika.utils.session_resolve import TrialAbsent, read_close_record
from nika.utils.session_store import SessionStore
from nika.workflows.benchmark.attempt import (
    TrialChanged,
    claim,
    generation,
    publish_claim,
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
        "api_version": getattr(engine, "api_version", API_VERSION),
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
    try:
        store = SessionStore()
        with store.mutation_lock():
            if nonce := generation.get():
                try:
                    runtime = store.get_session(handle.session_id)
                except FileNotFoundError:
                    pass  # Remote deployments may have no host record.
                else:
                    # A failed start has no agent session ID to compare.
                    if runtime.get("launcher_nonce") not in (nonce, None) or (
                        handle.agent_session_id is not None
                        and runtime.get("agent_session_id") != handle.agent_session_id
                    ):
                        raise TrialChanged(
                            f"Runtime of {handle.session_id} was replaced before "
                            f"{handle.trial_path} was published"
                        )
            # A crash immediately after the exclusive link must leave a claim.
            # The parent checks all identity fields against the published file.
            publish_claim(claim.get(), record)
            write_json_atomic(
                handle.trial_path / RUN_FILENAME, order_run_json(record), exclusive=True
            )
    except FileExistsError as exc:
        # The parent must not finalize or retry another worker's trial.
        raise TrialChanged(f"Trial already exists at {handle.trial_path}") from exc
    return record


def _matches_owner(
    run: dict[str, Any],
    *,
    session_id: str | None = None,
    agent_session_id: str | None = None,
    created_at: str | None = None,
) -> bool:
    if session_id is not None and run.get("session_id") not in (None, session_id):
        return False
    if agent_session_id is not None and run.get("agent_session_id") != agent_session_id:
        return False
    if created_at is not None and run.get("created_at") != created_at:
        return False
    return True


def patch_trial_record_unlocked(
    trial_dir: str | Path,
    mutate: Callable[[dict[str, Any]], None],
    *,
    session_id: str | None = None,
    agent_session_id: str | None = None,
    created_at: str | None = None,
    allow_missing: bool = False,
) -> dict[str, Any] | None:
    """Verify attempt ownership and patch ``run.json`` without acquiring the lock.

    Raises ``TrialChanged`` if ownership was lost or if ``run.json`` disappeared
    (unless *allow_missing* is True and no ownership facts were expected).
    Returns the updated record snapshot, or ``None`` when *allow_missing* skipped
    an absent file.
    """
    path = Path(trial_dir) / RUN_FILENAME
    run = read_json_record(path)
    if run is None:
        if allow_missing and agent_session_id is None and created_at is None:
            return None
        raise TrialChanged(f"Trial record disappeared at {trial_dir}")
    if not _matches_owner(
        run,
        session_id=session_id,
        agent_session_id=agent_session_id,
        created_at=created_at,
    ):
        raise TrialChanged(
            f"Trial ownership changed at {trial_dir} "
            f"for session {session_id or run.get('session_id')}"
        )
    updated: list[dict[str, Any]] = []

    def _apply(current: dict[str, Any]) -> None:
        if not _matches_owner(
            current,
            session_id=session_id,
            agent_session_id=agent_session_id,
            created_at=created_at,
        ):
            raise TrialChanged(f"Trial ownership changed at {trial_dir}")
        mutate(current)
        updated.append(dict(current))

    if not update_run_json(trial_dir, _apply):
        raise TrialChanged(f"Trial record disappeared at {trial_dir}")
    return updated[0] if updated else read_json_record(path)


def patch_trial_record(
    trial_dir: str | Path,
    mutate: Callable[[dict[str, Any]], None],
    *,
    session_id: str | None = None,
    agent_session_id: str | None = None,
    created_at: str | None = None,
    allow_missing: bool = False,
    locked: bool = False,
    store: SessionStore | None = None,
) -> dict[str, Any] | None:
    """Verify attempt ownership under the session mutation lock and patch ``run.json``."""
    guard = nullcontext() if locked else (store or SessionStore()).mutation_lock()
    with guard:
        return patch_trial_record_unlocked(
            trial_dir,
            mutate,
            session_id=session_id,
            agent_session_id=agent_session_id,
            created_at=created_at,
            allow_missing=allow_missing,
        )


class TrialRecord(Session):
    """The frontend's ``run.json`` of one running benchmark trial.

    It behaves like the ``Session`` that ``start_agent`` stamps, but each
    update patches only its own fields in ``run.json`` and never touches the
    engine's session document.
    """

    _owner_session_id: str | None = None
    _owner_agent_session_id: str | None = None
    _owner_created_at: str | None = None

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
        record._owner_session_id = handle.session_id
        record._owner_agent_session_id = handle.agent_session_id
        record._owner_created_at = values.get("created_at")
        return record

    def update_session(self, **values: Any) -> None:
        patch_trial_record(
            self.session_dir,
            lambda run: run.update(values),
            session_id=self._owner_session_id,
            agent_session_id=self._owner_agent_session_id,
            created_at=self._owner_created_at,
            store=self.store,
        )
        self._apply_session_meta(values)

    def end_session(self) -> None:
        """Record agent completion separately from the engine's close stamp."""
        self.update_session(agent_end_time=datetime.now().isoformat())

    def _write_session(self) -> str:
        raise NotImplementedError("TrialRecord patches only its own fields")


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


def mark_session_aborted(
    session_dir: Path,
    *,
    session_id: str | None = None,
    agent_session_id: str | None = None,
    created_at: str | None = None,
    locked: bool = False,
) -> None:
    """Stamp ``run.json`` as aborted after Ctrl+C cleanup (overrides finished)."""

    def _abort(run_meta: dict[str, Any]) -> None:
        run_meta["status"] = "aborted"
        if not run_meta.get("outcome"):
            run_meta["outcome"] = "aborted"

    patch_trial_record(
        session_dir,
        _abort,
        session_id=session_id,
        agent_session_id=agent_session_id,
        created_at=created_at,
        allow_missing=True,
        locked=locked,
    )
    close_open_stages(session_dir, "aborted")


def ensure_messages_file(session_dir: Path) -> None:
    path = session_dir / MESSAGES_FILENAME
    try:
        path.open("x", encoding="utf-8").close()
    except FileExistsError:
        pass


def set_trial_outcome(
    session_dir: Path,
    *,
    outcome: str,
    status: str = "finished",
    agent_error: str | None = None,
    score_status: str | None = None,
    session_id: str | None = None,
    agent_session_id: str | None = None,
    created_at: str | None = None,
    locked: bool = False,
) -> dict[str, Any] | None:
    def _stamp(run_meta: dict[str, Any]) -> None:
        run_meta["outcome"] = outcome
        run_meta["status"] = status
        if agent_error is not None:
            run_meta["agent_error"] = agent_error
        if score_status is not None:
            run_meta["score_status"] = score_status
        # Watchdog kills never reach session.end_session(); stamp end_time here
        # so inspect Duration is not "—" for counted agent_failed / error slots.
        if not run_meta.get("end_time"):
            run_meta["end_time"] = datetime.now().isoformat()

    return patch_trial_record(
        session_dir,
        _stamp,
        session_id=session_id,
        agent_session_id=agent_session_id,
        created_at=created_at,
        locked=locked,
    )


def stamp_trial_status(
    trial_dir: str | Path,
    status: str,
    *,
    expected_session_id: str | None = None,
    expected_agent_session_id: str | None = None,
    expected_created_at: str | None = None,
    runtime_session_id: str | None = None,
    locked: bool = False,
) -> None:
    """Record the final session status after the engine stopped the trial.

    Records that the frontend did not write, such as hands-on sessions and
    older trials, are left to their session. Raises ``TrialChanged`` when an
    expected attempt no longer owns ``run.json``.
    """
    path = Path(trial_dir) / RUN_FILENAME
    store = SessionStore()
    guard = nullcontext() if locked else store.mutation_lock()
    with guard:
        run = read_close_record(path)
        if not run:
            if expected_agent_session_id is not None or expected_created_at is not None:
                raise TrialChanged(f"Trial record disappeared at {trial_dir}")
            return
        if not _matches_owner(
            run,
            session_id=expected_session_id,
            agent_session_id=expected_agent_session_id,
            created_at=expected_created_at,
        ):
            raise TrialChanged(
                f"Trial ownership changed at {trial_dir} "
                f"for session {expected_session_id or run.get('session_id')}"
            )
        if ENGINE_RECORD_KEY not in run:
            return
        # Legacy trial records can use a different key from the live store.
        sid = runtime_session_id or expected_session_id or run.get("session_id")
        if sid and store.is_running(sid):
            raise TrialChanged(f"Session {sid} still running after stop")
        if status == "finished" and run.get("status") in ("aborted", "error"):
            return
        run["status"] = status
        run["end_time"] = run.get("end_time") or datetime.now().isoformat()
        write_json_atomic(path, order_run_json(run))


def stop_trial(
    engine: LifecycleProtocol,
    handle: TrialHandle,
    *,
    status: TrialStopStatus = "finished",
    created_at: str | None = None,
    expected_session_id: str | None = None,
) -> None:
    """Stop the trial on its engine, then record its final status.

    A trial the engine already removed still gets its status. Never holds the
    session mutation lock across the engine RPC.
    """
    owner_sid = (
        handle.session_id if expected_session_id is None else expected_session_id
    )
    if created_at or handle.agent_session_id:
        with SessionStore().mutation_lock():
            current = read_close_record(handle.trial_path / RUN_FILENAME)
            if current and not _matches_owner(
                current,
                session_id=owner_sid,
                agent_session_id=handle.agent_session_id,
                created_at=created_at,
            ):
                raise TrialChanged(
                    f"Trial changed before teardown at {handle.trial_path}"
                )
    absent = None
    try:
        engine.stop_trial(handle, status=status)
    except TrialAbsent as exc:
        absent = exc
    stamp_trial_status(
        handle.trial_path,
        status,
        expected_session_id=owner_sid,
        expected_agent_session_id=handle.agent_session_id,
        expected_created_at=created_at,
        runtime_session_id=handle.session_id,
    )
    if absent is not None:
        raise absent
