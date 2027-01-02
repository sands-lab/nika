"""Pack and unpack remote session artifact trees."""

from __future__ import annotations

import io
import tarfile
import tempfile
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path

from nika.utils.session_artifacts import append_jsonl_lines, read_json_record
from nika.utils.session_store import SessionStore


def artifact_owner(root: Path):
    row = read_json_record(root / "run.json")
    if row is None:
        if (root / "run.json").exists():
            raise ValueError("Unreadable trial record")
        return None
    return tuple(row.get(k) for k in ("session_id", "agent_session_id", "created_at"))


def publish_archive(
    payload: bytes,
    root: Path,
    owner,
    skip: Collection[str],
    *,
    session_id: str | None = None,
    agent: str | None = None,
):
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.parent) as temp:
        staged = unpack_session_dir(payload, temp, skip=skip)
        store = SessionStore()
        with store.mutation_lock():
            if session_id:
                try:
                    runtime = store.get_session(session_id)
                except FileNotFoundError:
                    runtime = None
                if runtime and (
                    runtime.get("agent_session_id") != agent
                    or Path(runtime["session_dir"]).resolve() != root.resolve()
                ):
                    raise ValueError("Runtime replaced during transfer")
            if artifact_owner(root) != owner:
                raise ValueError("Trial changed during artifact transfer")
            publish_files(staged, root)


def publish_files(staged: Path, root: Path):
    """Publish privately extracted files under the caller's verified slot lock."""
    for path in staged.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        dest = root / path.relative_to(staged)
        if not dest.resolve().is_relative_to(root.resolve()):
            raise ValueError("Invalid artifact path")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.suffix == ".jsonl" and dest.is_file():
            append_missing_lines(dest, path.read_text("utf-8"))
        else:
            path.replace(dest)


def pack_session_dir(session_dir: str | Path) -> bytes:
    """Return a gzip-compressed tar of *session_dir* (directory itself as ``.``)."""
    root = Path(session_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"Session directory not found: {root}")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(root, arcname=".")
    return buf.getvalue()


def unpack_session_dir(
    payload: bytes, dest_dir: str | Path, *, skip: Collection[str] = ()
) -> Path:
    """Extract a session artifact tarball into *dest_dir*.

    Files are overwritten, except ``*.jsonl`` logs that already exist locally:
    the agent host appends its own events (``agent_start``, the agent trace) to
    the same files, so remote lines it does not have yet are appended instead.
    Top-level files named in *skip* stay as they are locally.
    """
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO(payload)
    with tarfile.open(fileobj=buf, mode="r:gz") as tar:
        logs, others = [], []
        for member in tar.getmembers():
            # Python 3.12+: the data filter rejects path traversal (CVE-2007-4559).
            member = tarfile.data_filter(member, str(dest))
            if Path(member.name).as_posix().removeprefix("./") in skip:
                continue
            is_log = member.isfile() and member.name.endswith(".jsonl")
            (logs if is_log and (dest / member.name).is_file() else others).append(
                member
            )
        tar.extractall(dest, members=others, filter="data")
        for member in logs:
            stream = tar.extractfile(member)
            if stream is None:
                raise tarfile.ExtractError(f"Missing log contents for {member.name}")
            with stream:
                remote = stream.read().decode("utf-8")
            append_missing_lines(dest / member.name, remote)
    return dest


@dataclass
class LogProgress:
    """Per-source occurrence counts and cached mirror counts between polls."""

    source: Counter[str] = field(default_factory=Counter)
    local: Counter[str] = field(default_factory=Counter)
    size: int = -1


def append_missing_lines(
    path: Path, remote: str, progress: LogProgress | None = None
) -> None:
    """Match each source occurrence once, including pulls between live polls."""
    if not remote:
        return
    state = progress or LogProgress()
    # Local writers and full pulls also append. Recount after an external
    # append, but do not rescan an entire trace on each ordinary poll.
    size = path.stat().st_size if path.is_file() else 0
    if size != state.size:
        state.local = (
            Counter(path.read_text(encoding="utf-8").split("\n")) if size else Counter()
        )
    chunk: Counter[str] = Counter()
    new = []
    for line in remote.replace("\r\n", "\n").split("\n"):
        if line.strip():
            chunk[line] += 1
            if state.source[line] + chunk[line] > state.local[line]:
                new.append(line)
    append_jsonl_lines(path, new)
    if progress is not None:
        state.source.update(chunk)
        state.local.update(new)
        state.size = size + sum(len(line.encode("utf-8")) + 1 for line in new)
