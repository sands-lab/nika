"""Clean one trial slot without disturbing another run that reused its ID."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from stat import S_ISLNK
from typing import Any

import nika.agents.sandbox.backend  # noqa: F401 - Register cleanup hooks for standalone resume.
from nika.execution.session_close import close_session
from nika.utils.session_artifacts import is_artifact_id, read_json_record
from nika.utils.session_store import SessionStore
from nika.workflows.benchmark.attempt import owns_registration, slot_lease
from nika.workflows.benchmark.engine_lifecycle import (
    recorded_engine,
    stop_recorded_trial,
)

_TEARDOWN_MUTABLE_KEYS = frozenset({"status", "end_time", "updated_at"})
_TERMINAL_STATUSES = frozenset({"finished", "aborted", "error"})
_observed_slot_record: ContextVar[tuple[Path, dict[str, Any]] | None] = ContextVar(
    "nika_observed_slot_record", default=None
)


@contextmanager
def observed_trial_record(slot: Path, record: dict[str, Any]) -> Iterator[None]:
    """Carry the scanned trial record into cleanup for ownership verification."""
    token = _observed_slot_record.set((slot.resolve(), record))
    try:
        yield
    finally:
        _observed_slot_record.reset(token)


class UnsafeSlot(Exception):
    """A trial slot that must not be changed. The message says what to do."""


class MovedSlot(UnsafeSlot):
    """The trial was recorded in another directory."""


def read_trial_slot(slot: Path) -> dict[str, Any]:
    """Return the slot's record, or {} for an uninitialized slot."""
    record = slot / "run.json"
    unreadable = UnsafeSlot(
        "its run.json is unreadable. Check that no lab of this trial is running, "
        "then delete the directory."
    )
    try:
        # A dangling link or a regular file in place of a directory blocks reuse.
        for part in (slot.parent, slot, record):
            if S_ISLNK(part.lstat().st_mode):
                raise UnsafeSlot(f"{part} is a symbolic link. Replace it.")
    except FileNotFoundError:
        return {}
    except NotADirectoryError:
        raise UnsafeSlot("a file is in its place. Move the file.") from None
    except OSError as exc:
        raise UnsafeSlot(f"{exc}.") from exc
    try:
        meta = read_json_record(record)
        if not meta:
            raise unreadable
        sid = meta.get("session_id")
        if sid is not None and not is_artifact_id(sid):
            raise unreadable
        owner = meta.get("session_dir")
        if owner and Path(owner).resolve() != slot.resolve():
            raise MovedSlot(
                f"its run.json belongs to {owner}. To run this trial again, move the "
                "results back or use a new results directory."
            )
        if any(
            meta.get(k) is not None and not isinstance(meta[k], str)
            for k in ("outcome", "score_status")
        ):
            raise unreadable
        return meta
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise unreadable from exc


def trial_slot_record(slot: Path) -> dict[str, Any] | None:
    """Return {} for an uninitialized slot and None if unsafe to modify."""
    try:
        return read_trial_slot(slot)
    except UnsafeSlot:
        return None


def trial_runtime(
    store: SessionStore, sid: str, slot: Path, metadata: dict | None
) -> dict | None:
    """The session index omits agent identity. Check the live record before stopping."""
    if (
        not is_artifact_id(sid)
        or metadata is None
        or metadata.get("session_id", sid) != sid
    ):
        raise ValueError("invalid or conflicting trial ownership")
    try:
        runtime = store.get_session(sid)
    except FileNotFoundError:
        return None
    if (
        metadata.get("agent_session_id")
        and runtime.get("agent_session_id") != metadata["agent_session_id"]
    ):
        raise ValueError("runtime belongs to a different agent session")
    _require_slot(runtime, sid, slot)
    return runtime


def _require_slot(record: dict, sid: str, slot: Path) -> None:
    owner = record.get("session_dir")
    if not owner or Path(owner).resolve() != slot.resolve():
        raise ValueError(f"session {sid} belongs to {owner or 'an unknown directory'}")


def _same_path(left: Any, right: Any) -> bool:
    if not left or not right:
        return left == right
    try:
        return Path(str(left)).resolve() == Path(str(right)).resolve()
    except OSError:
        return False


def _same_attempt(
    observed: dict[str, Any],
    current: dict[str, Any] | None,
    *,
    original_runtime: dict[str, Any] | None = None,
    session_id: str,
    slot: Path,
    allow_teardown_updates: bool,
) -> bool:
    """Return True when *current* still represents the same trial attempt as *observed*.

    When *allow_teardown_updates* is True, expected terminal mutations from
    teardown (terminal ``status``, newly stamped ``end_time``, ``updated_at``,
    and legacy fields copied from the original runtime doc) are permitted. Any
    new identity or completion facts from a replacement attempt are rejected.
    """
    if current is None:
        return False
    if not observed:
        return not current
    if not current:
        return False
    for key, value in observed.items():
        if key == "session_dir":
            if not _same_path(current.get(key), value):
                return False
            continue
        if key == "status":
            cur_status = current.get(key)
            if cur_status == value:
                continue
            if allow_teardown_updates and cur_status in _TERMINAL_STATUSES:
                continue
            return False
        if key == "end_time":
            cur_end = current.get(key)
            if cur_end == value:
                continue
            if allow_teardown_updates and not value and isinstance(cur_end, str):
                continue
            return False
        if key == "updated_at":
            if current.get(key) == value or allow_teardown_updates:
                continue
            return False
        if key not in current or current[key] != value:
            return False

    for key, value in current.items():
        if key in observed:
            continue
        if not allow_teardown_updates:
            return False
        if key == "status":
            if value not in _TERMINAL_STATUSES:
                return False
            continue
        if key in _TEARDOWN_MUTABLE_KEYS:
            continue
        if key == "session_id" and value == session_id:
            continue
        if key == "session_dir" and _same_path(value, slot):
            continue
        if (
            original_runtime is not None
            and key in original_runtime
            and original_runtime[key] == value
        ):
            continue
        return False
    return True


def _check_owner(
    store: SessionStore, sid: str, slot: Path
) -> tuple[dict | None, str | None, dict[str, Any]]:
    metadata = trial_slot_record(slot)
    runtime = trial_runtime(store, sid, slot, metadata)
    assert metadata is not None
    indexed = store.index.get_row(sid)
    if indexed is None:
        return runtime, None, metadata
    _require_slot(indexed, sid, slot)
    return runtime, indexed["session_dir"], metadata


def _owns_unidentified(slot: Path, runtime: dict) -> bool:
    """Match a live registration when run.json has no agent session ID.

    Pinned engines never store launcher nonces, and 0.1.0 has no agent IDs.
    The run's engine record and both slot leases, which the caller holds,
    identify their registrations.
    """
    if owns_registration(slot, runtime):
        return True
    return not runtime.get("launcher_nonce") and recorded_engine(slot) is not None


def cleanup_benchmark_session(
    session_id: str,
    session_dir: str | Path,
    *,
    expected_record: dict[str, Any] | None = None,
) -> bool:
    """Retain a slot if ownership is uncertain or teardown does not succeed."""
    slot = Path(session_dir)
    if expected_record is None:
        carried = _observed_slot_record.get()
        if carried is not None and carried[0] == slot.resolve():
            expected_record = carried[1]
    try:
        with slot_lease(slot), slot_lease(slot, worker=True):
            store = SessionStore()
            original, original_owner, observed_meta = _check_owner(
                store, session_id, slot
            )
            if expected_record is not None and not _same_attempt(
                expected_record,
                observed_meta,
                original_runtime=original,
                session_id=session_id,
                slot=slot,
                allow_teardown_updates=False,
            ):
                raise ValueError("trial slot changed before cleanup")
            unidentified = not observed_meta or (
                expected_record is not None
                and not expected_record.get("agent_session_id")
            )
            if (
                original is not None
                and unidentified
                and not _owns_unidentified(slot, original)
            ):
                raise ValueError("Live deployment has no proven scan identity")
            observed_agent_id = observed_meta.get("agent_session_id") or (
                original.get("agent_session_id") if original is not None else None
            )
            if not stop_recorded_trial(
                session_id,
                slot,
                status="aborted",
                agent_session_id=observed_agent_id,
            ):
                runtime_now, _owner_now, meta_now = _check_owner(
                    store, session_id, slot
                )
                if runtime_now != original or not _same_attempt(
                    observed_meta,
                    meta_now,
                    original_runtime=original,
                    session_id=session_id,
                    slot=slot,
                    allow_teardown_updates=False,
                ):
                    raise ValueError("runtime changed before local cleanup")
                if original is not None or observed_meta or original_owner is not None:
                    from nika.agents.sandbox.backend import (
                        ensure_sandbox_hooks_registered,
                    )

                    ensure_sandbox_hooks_registered()
                    close_session(
                        session_id=session_id,
                        undeploy=True,
                        session_dir=slot,
                        expected_agent_session_id=observed_agent_id,
                    )

            # Stop may take minutes. Never hold the lock across backend calls.
            # No registration can claim this slot between the final check and removal.
            with store.mutation_lock():
                runtime, owner, current_meta = _check_owner(store, session_id, slot)
                if runtime is not None:
                    raise ValueError("session still active or replaced during cleanup")
                if not _same_attempt(
                    observed_meta,
                    current_meta,
                    original_runtime=original,
                    session_id=session_id,
                    slot=slot,
                    allow_teardown_updates=True,
                ):
                    raise ValueError("trial slot replaced during cleanup")
                if owner is not None and not store.index.purge(
                    session_id, session_dir=owner
                ):
                    raise ValueError("session index changed during cleanup")
                if slot.exists():
                    shutil.rmtree(slot)
    except Exception as exc:  # noqa: BLE001 - retain slot when cleanup fails
        print(f"WARNING: retaining trial slot {slot}: {exc}")
        return False
    return True
