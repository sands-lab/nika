"""A launcher holds the slot lease. A worker publishes its exact record identity."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from enum import IntEnum
from pathlib import Path
from typing import Any

from nika.engine_protocol import EngineError
from nika.utils.locks import host_file_lock
from nika.utils.session_artifacts import read_json_record, write_json_atomic
from nika.utils.session_store import SessionStore

TRIALS_DIRNAME = "trials"

claim: ContextVar[Any] = ContextVar("worker_claim", default=None)
generation: ContextVar[str | None] = ContextVar("vm_generation", default=None)
cleanup_claims: ContextVar[dict | None] = ContextVar("cleanup_claims", default=None)


class TrialChanged(EngineError):
    """The caller no longer owns the trial and must stop writing."""


class WorkerState(IntEnum):
    """State shared with the launcher independently of the process exit code."""

    ACTIVE = 0
    OWNERSHIP_LOST = 1
    COMPLETED = 2


def store_session_id_for_trial(
    trial_id: str | None, result_dir: str | Path | None
) -> str | None:
    """Return a SessionStore key that stays unique across parallel result roots.

    Benchmark trial *slots* live under ``{result_dir}/trials/{trial_id}/``. The
    global SessionStore file is ``runtime/sessions/{session_id}.json``. Using the
    bare ``trial_id`` as ``session_id`` makes two concurrent ``nika benchmark
    run`` processes on the same task (different ``--result_dir``) clobber one
    lab/session. Suffix a short hash of the resolved result root so parallel
    agents stay isolated while resume within one result root stays stable.
    """
    if not trial_id:
        return None
    if not result_dir:
        return trial_id
    digest = hashlib.sha1(str(Path(result_dir).resolve()).encode()).hexdigest()[:8]
    return f"{trial_id}__r{digest}"


def trials_root(result_dir: Path) -> Path:
    return result_dir / TRIALS_DIRNAME


def identity(record: dict) -> dict:
    return {k: record.get(k) for k in ("session_id", "agent_session_id", "created_at")}


def publish_claim(target: Any, record: dict):
    if target is not None:
        target.value = json.dumps(identity(record)).encode()


def claimed(target: Any) -> dict | None:
    if target is None or not isinstance(target.value, bytes) or not target.value:
        return None
    try:
        return json.loads(target.value)
    except ValueError:
        return None


def verify_claim(slot: Path, owner: dict | None):
    row = read_json_record(slot / "run.json")
    if not owner or not row or identity(row) != owner:
        raise TrialChanged(f"No matching worker claim for {slot}")
    return row


def _launch_path(slot: Path) -> Path:
    key = hashlib.sha256(str(slot.resolve()).encode()).hexdigest()
    return SessionStore().sessions_dir / ".attempts" / key


def record_launch(slot: Path, nonce: str) -> None:
    path = _launch_path(slot)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, {"nonce": nonce})


def owns_registration(slot: Path, runtime: dict, nonce: str | None = None) -> bool:
    saved = (read_json_record(_launch_path(slot)) or {}).get("nonce")
    return bool(
        saved
        and (nonce is None or nonce == saved)
        and saved == runtime.get("launcher_nonce")
        and runtime.get("agent_session_id")
        and runtime.get("session_dir")
        and Path(runtime["session_dir"]).resolve() == slot.resolve()
    )


@contextmanager
def slot_lease(slot: Path, *, worker: bool = False):
    key = hashlib.sha256(str(slot.resolve()).encode()).hexdigest()
    with host_file_lock(
        SessionStore().sessions_dir / (".workers" if worker else ".launchers") / key,
        blocking=False,
    ):
        yield
