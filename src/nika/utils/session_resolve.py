"""Resolve runtime and saved session directories for CLI commands and workflows."""

from __future__ import annotations

import errno
import json
from pathlib import Path

from nika.config import resolve_results_root
from nika.utils.errors import NikaConfigError, NikaRuntimeError
from nika.utils.session_artifacts import (
    ENGINE_RECORD_KEY,
    FRONTEND_TRIAL_RECORD,
    RUN_FILENAME,
    TRIAL_RECORD_KEY,
    flat_trial_record,
    is_job_run_dir,
    iter_session_dirs,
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


class TrialAbsent(NikaRuntimeError, FileNotFoundError):
    """No session document, index row or trial record exists."""


class AmbiguousSessionError(NikaConfigError, ValueError):
    """A bare session id matches more than one session directory."""


def session_dir_key(session_dir: Path, results_root: Path | None = None) -> str:
    """Relative POSIX path under *results_root* (preserving symlinks); fallback to name."""
    if results_root is not None:
        try:
            return (
                session_dir.absolute()
                .relative_to(Path(results_root).absolute())
                .as_posix()
            )
        except ValueError:
            try:
                return (
                    session_dir.resolve()
                    .relative_to(Path(results_root).resolve())
                    .as_posix()
                )
            except ValueError:
                pass
    return session_dir.name


def _read_run_document(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def find_session_dirs(
    keys: list[str],
    *,
    results_root: Path,
    skip_ambiguous: bool,
    store: SessionStore | None = None,
    allow_outside_root_from_index: bool = False,
) -> dict[str, Path]:
    """Canonical resolver mapping session keys/IDs to directories under *results_root*.

    Resolves direct relative paths first, optionally checks the session index,
    then scans ``iter_session_dirs(results_root)`` once for all remaining IDs.
    """
    root = results_root.absolute()
    found: dict[str, Path] = {}
    pending: dict[str, list[Path]] = {}
    for key in dict.fromkeys(keys):
        raw = str(key or "").strip()
        if not raw or Path(raw).is_absolute() or ".." in Path(raw).parts:
            continue
        # Keep symlink names under the selected root in the session key.
        path = root / raw
        try:
            if (path / RUN_FILENAME).is_file() and not is_job_run_dir(path):
                found[key] = path
                continue
        except OSError as exc:
            # A stored session ID need not fit in a filename.
            if exc.errno != errno.ENAMETOOLONG:
                raise
        if store is not None:
            row = store.index.get_row(raw)
            if row and row.get("session_dir"):
                indexed = Path(row["session_dir"])
                if (indexed / RUN_FILENAME).is_file() and (
                    allow_outside_root_from_index or indexed.is_relative_to(root)
                ):
                    found[key] = indexed
                    continue
        pending[key] = []

    if not pending:
        return {key: found[key] for key in keys if key in found}
    for path in iter_session_dirs(root):
        run = _read_run_document(path / RUN_FILENAME) or {}
        for alias in {
            str(run.get("session_id") or path.name),
            path.name,
            session_dir_key(path, root),
        }:
            if alias in pending:
                pending[alias].append(path)
    for key, matches in pending.items():
        if not matches:
            continue
        named = [d for d in matches if d.name == key]
        if len(matches) == 1 or len(named) == 1:
            found[key] = (named or matches)[0]
        elif not skip_ambiguous:
            choices = ", ".join(sorted(session_dir_key(d, root) for d in matches))
            raise AmbiguousSessionError(
                f"Session id {key!r} matches several sessions ({choices}); use the session key"
            )
    return {key: found[key] for key in keys if key in found}


def find_session_dir(
    session_id: str,
    *,
    results_root: Path | None = None,
    store: SessionStore | None = None,
    allow_outside_root_from_index: bool = False,
) -> Path | None:
    """Resolve a single session directory, raising ``AmbiguousSessionError`` on ties."""
    root = Path(results_root or resolve_results_root()).absolute()
    return find_session_dirs(
        [session_id],
        results_root=root,
        skip_ambiguous=False,
        store=store,
        allow_outside_root_from_index=allow_outside_root_from_index,
    ).get(session_id)


def find_closed_session_dir(
    session_id: str,
    *,
    result_dir: str | Path | None = None,
    store: SessionStore | None = None,
) -> Path:
    """Resolve a closed session's directory, returning the default direct path if absent."""
    results_root = resolve_results_root(result_dir)
    found = find_session_dir(
        session_id,
        results_root=results_root,
        store=store,
        allow_outside_root_from_index=result_dir is None,
    )
    return found if found is not None else results_root / session_id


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
