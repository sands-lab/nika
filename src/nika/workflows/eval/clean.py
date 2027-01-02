"""Remove persisted evaluation artifacts and runtime session documents."""

from __future__ import annotations

import shutil
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from nika import config
from nika.utils.session_artifacts import (
    is_finished_session,
    iter_session_dirs,
    read_json_record,
)
from nika.utils.session_store import SessionStore


@dataclass(frozen=True)
class EvalCleanReport:
    session_files_removed: int
    results_entries_removed: int


def clean_target(results_dir: str | Path | None = None) -> Path:
    """Select the canonical directory shown in the confirmation prompt."""
    root = config.resolve_results_root(results_dir)
    _check_target(root)
    return root


def _check_target(root: Path) -> None:
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError("Results directory changed after confirmation")
    for protected in (
        Path.home(),
        config.REPO_ROOT,
        config.runtime_dir(),
        config.cache_dir(),
    ):
        if protected.resolve().is_relative_to(root):
            raise ValueError(f"Unsafe evaluation cleanup target: {root}")
    if root.exists() and not root.is_dir():
        raise ValueError(f"Not a results directory: {root}")


def run_eval_clean(
    *,
    results_dir: str | Path | None = None,
    sessions_dir: str | Path | None = None,
    db_path: str | Path | None = None,
    force: bool = False,
    confirmed_root: Path | None = None,
) -> EvalCleanReport:
    """Retire finished sessions under the selected root, leaving live slots intact."""
    root = confirmed_root if confirmed_root is not None else clean_target(results_dir)
    store = SessionStore(sessions_dir, db_path)
    removed = 0
    entries = 0
    retired = None
    # ExitStack retires directories only after the lock is released, even
    # when a later unlink or index update fails.
    with ExitStack() as cleanup, store.mutation_lock():
        _check_target(root)
        rows = store.list_all_sessions()
        docs = {
            path: store.get_session(path.stem)
            for path in store.sessions_dir.glob("*.json")
        }
        records = [*rows, *docs.values()]
        active = [
            row
            for row in records
            if row.get("status") == "running" or not is_finished_session(row)
        ]
        running = {row["session_id"] for row in active}
        if running and not force:
            raise ValueError(
                f"Running sessions found ({', '.join(sorted(running))}). Close them first or pass --force to skip them."
            )
        live_dirs = {
            Path(row["session_dir"]).resolve()
            for row in active
            if row.get("session_dir")
        }
        finished = {}
        for path in iter_session_dirs(root):
            if path.resolve() != path or (path / "run.json").is_symlink():
                continue
            meta = read_json_record(path / "run.json")
            if not meta or not isinstance(meta.get("session_id"), str):
                continue
            sid = meta["session_id"]
            if sid in running or any(
                live.is_relative_to(path) or path.is_relative_to(live)
                for live in live_dirs
            ):
                continue
            if meta.get("status") == "running" or not is_finished_session(meta):
                continue
            finished[path] = sid

        def selected(row: dict) -> bool:
            sid = row["session_id"]
            if sid in running:
                return False
            path = (
                Path(row["session_dir"]).resolve()
                if row.get("session_dir")
                else root / sid
            )
            return finished.get(path) == sid or (
                path.is_relative_to(root) and not path.exists()
            )

        selected_docs = [path for path, doc in docs.items() if selected(doc)]
        selected_rows = [row for row in rows if selected(row)]
        for path in finished:
            if retired is None:
                retired = Path(tempfile.mkdtemp(prefix=".retired-", dir=root))
                cleanup.callback(shutil.rmtree, retired)
            path.rename(retired / str(entries))
            entries += 1
        csv = root / "0_summary" / "evaluation_summary.csv"
        if csv.resolve() == csv and csv.is_file():
            csv.unlink()
            entries += 1

        for path in selected_docs:
            path.unlink()
            removed += 1
        for row in selected_rows:
            store.index.purge(row["session_id"], session_dir=row["session_dir"])

    return EvalCleanReport(removed, entries)
