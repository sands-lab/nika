"""Session result directory helpers (no evaluator/agent imports)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from collections.abc import Callable
from contextlib import AbstractContextManager
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from nika.config import RESULTS_DIR
from nika.config import sessions_dir as default_sessions_dir
from nika.utils.locks import host_file_lock

logger = logging.getLogger(__name__)

GROUND_TRUTH_FILENAME = "ground_truth.json"
SUBMISSION_FILENAME = "submission.json"
EVAL_METRICS_FILENAME = "eval_metrics.json"
LLM_JUDGE_FILENAME = "llm_judge.json"
RUN_FILENAME = "run.json"
SESSION_EVENTS_FILENAME = "nika.jsonl"

# Field names in persisted runs and injection records.
HEALTHY_FAILURE = "healthy"
FAILURE_NAMES_KEY = "problem_names"
FAILURE_NAME_KEY = "problem_name"
FAILURE_CLASS_KEY = "problem_class"

SessionStatus = Literal["running", "finished", "aborted", "error"]

_TERMINAL_STATUSES = frozenset(
    {"finished", "aborted", "error", "interrupted", "failed"}
)

# Preferred key order for human-readable ``run.json``. Agent / failure fields
# come first; bulky inventory (``metadata.machine_identities``) and paths last.
# Unknown keys keep their relative order between the known blocks.
_RUN_JSON_KEY_ORDER: tuple[str, ...] = (
    "session_id",
    "agent_session_id",
    "status",
    "outcome",
    "agent_error",
    "trial_id",
    "trial_index",
    "case_key",
    "candidate_option_id",
    "scenario_name",
    "scenario_topo_size",
    "lab_name",
    "backend",
    FAILURE_NAMES_KEY,
    "failure_domain",
    "agent_type",
    "llm_provider",
    "model",
    "reasoning_effort",
    "max_tokens",
    "task_description",
    "start_time",
    "end_time",
    "created_at",
    "updated_at",
    "eval_metrics",
    "benchmark_id",
    "benchmark_version",
    "benchmark_split",
    "benchmark_run_id",
    "benchmark_official",
    "benchmark_n_trials",
    "scoring_id",
    "nika_git_commit",
    "fault_ontology",
    "session_dir",
    "scenario_params",
    "topology_file",
    "runtime_workdir",
)


# Key of the engine's record in a benchmark trial's ``run.json``. The frontend
# writes that file; it stores the engine's identity and the ``environment`` map
# from the engine's trial handle under this key, verbatim.
ENGINE_RECORD_KEY = "engine"

# Session-document key naming who writes the trial's ``run.json``. A benchmark
# trial's frontend writes that file, so engine-side session writes leave it alone.
TRIAL_RECORD_KEY = "trial_record"
FRONTEND_TRIAL_RECORD = "frontend"

# Keys written last because they hold bulky inventories.
_RUN_JSON_TRAILING_KEYS: tuple[str, ...] = ("metadata", ENGINE_RECORD_KEY)


def append_jsonl_lines(
    path: Path,
    lines: list[str],
    *,
    dir_fd: int | None = None,
    is_active: Callable[[], bool] | None = None,
) -> None:
    """Append physical records even if the previous writer omitted its last LF."""
    if not lines:
        return
    if is_active is not None and not is_active():
        return
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
    if dir_fd is not None:
        fd = os.open(path.name, flags, 0o644, dir_fd=dir_fd)
    else:
        fd = os.open(path, flags, 0o644)
    with os.fdopen(fd, "r+b") as out:
        if is_active is not None and not is_active():
            return
        prefix = b""
        if out.seek(0, os.SEEK_END):
            out.seek(-1, os.SEEK_END)
            if out.read(1) != b"\n":
                prefix = b"\n"
        out.write(prefix + "\n".join(lines).encode("utf-8") + b"\n")


def order_run_json(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``payload`` with preferred ``run.json`` key order.

    Keys listed in ``_RUN_JSON_KEY_ORDER`` are emitted first (when present).
    Remaining keys keep insertion order, except ``metadata`` and ``engine``,
    which are always last so bulky machine inventory does not bury agent fields.
    """
    ordered: dict[str, Any] = {}
    for key in _RUN_JSON_KEY_ORDER:
        if key in payload:
            ordered[key] = payload[key]
    for key, value in payload.items():
        if key in ordered or key in _RUN_JSON_TRAILING_KEYS:
            continue
        ordered[key] = value
    for key in _RUN_JSON_TRAILING_KEYS:
        if key in payload:
            ordered[key] = payload[key]
    return ordered


def trial_environment(run_meta: dict[str, Any]) -> dict[str, Any]:
    """The deployed network's facts in a trial's ``run.json``.

    Benchmark trials store them under ``engine.environment``. Older trial
    records and hands-on sessions keep the same keys at the top level.
    """
    engine = run_meta.get(ENGINE_RECORD_KEY)
    if isinstance(engine, dict) and isinstance(engine.get("environment"), dict):
        return engine["environment"]
    return run_meta


def flat_trial_record(run_meta: dict[str, Any]) -> dict[str, Any]:
    """*run_meta* with its environment keys at the top level, for display.

    Readers that look up ``lab_name``, ``backend``, ``scenario_params`` or
    ``metadata`` use this view so they read both record layouts.
    """
    environment = trial_environment(run_meta)
    if environment is run_meta:
        return run_meta
    return {**environment, **run_meta}


def json_safe(value: Any) -> Any:
    """Convert ``value`` to JSON types; unknown objects become strings."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_safe(item) for item in value]
    return str(value)


def write_json_atomic(
    path: str | Path,
    data: Any,
    *,
    indent: int | None = 2,
    ensure_ascii: bool = True,
    sort_keys: bool = False,
    exclusive: bool = False,
    before_publish: Callable[[], None] | None = None,
) -> None:
    """Publish JSON atomically, refusing to replace a file when exclusive.

    Readers (resume scans, inspect, a parent watching a worker) never see a
    truncated or half-written document. Run *before_publish* only after the
    temporary file is complete. Raising leaves the existing file untouched.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=target.parent, prefix=f".{target.name}.", suffix=".tmp"
    )
    published = False
    try:
        # mkstemp uses 0600; keep the usual world-readable mode because
        # sandboxed agents may read mounted session files as another uid.
        try:
            mode = target.stat().st_mode & 0o777
        except OSError:
            mode = 0o644
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), mode)
            json.dump(
                data,
                handle,
                indent=indent,
                ensure_ascii=ensure_ascii,
                sort_keys=sort_keys,
                default=str,
            )
            if indent is not None:
                handle.write("\n")
            # A host crash must not leave an empty file under the final name.
            handle.flush()
            os.fsync(handle.fileno())
        if before_publish is not None:
            before_publish()
        if exclusive:
            # Link only a complete document. Concurrent creators get FileExistsError.
            os.link(tmp_name, target)
            published = True
            try:
                os.unlink(tmp_name)
            except OSError as exc:
                logger.warning("Could not remove temporary file %s: %s", tmp_name, exc)
        else:
            os.replace(tmp_name, target)
            published = True
    except BaseException:
        if not published:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def is_artifact_id(value: object) -> bool:
    """An artifact ID names a single file or directory within its parent's scope."""
    return (
        isinstance(value, str)
        and value not in {"", ".", ".."}
        and not any(c in value for c in ("/", "\\", "\x00"))
    )


def read_json_record(path: Path) -> dict[str, Any] | None:
    """Read one optional artifact, skipping missing or malformed records."""
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def update_run_json(
    session_dir: str | Path, mutate: Callable[[dict[str, Any]], bool | None]
) -> bool:
    """Skip publication when the record is absent, invalid or the mutation returns False."""
    run_path = Path(session_dir) / RUN_FILENAME
    run_meta = read_json_record(run_path)
    if run_meta is None:
        return False
    if mutate(run_meta) is False:
        return False
    write_json_atomic(run_path, order_run_json(run_meta))
    return True


TRACE_SEAL_KEY = "trace_seal"
TRACE_FILENAMES = ("messages.jsonl", SESSION_EVENTS_FILENAME)
# Regrading appends events to nika.jsonl after the trial; nothing appends to
# the agent transcript.
_APPEND_ONLY_TRACES = frozenset({SESSION_EVENTS_FILENAME})


def _read_bytes(path: Path, size: int | None = None) -> bytes:
    if not path.is_file():
        return b""
    with path.open("rb") as handle:
        return handle.read() if size is None else handle.read(size)


def session_mutation_lock(
    sessions_dir: Path | None = None,
) -> AbstractContextManager[None]:
    """Guard the slot without opening or rebuilding the session index."""
    return host_file_lock((sessions_dir or default_sessions_dir()) / ".ownership.lock")


def seal_traces(session_dir: str | Path, *, expected: dict | None = None) -> None:
    """Record each trace file's length and hash in ``run.json`` when a trial ends."""
    root = Path(session_dir)
    try:
        seal = {}
        for name in TRACE_FILENAMES:
            data = _read_bytes(root / name)
            seal[name] = {
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }

        def stamp(meta):
            if expected is None or all(meta.get(k) == v for k, v in expected.items()):
                meta[TRACE_SEAL_KEY] = seal
                return None
            return False

        with session_mutation_lock():
            update_run_json(root, stamp)
    except OSError:
        pass


def trace_seal_errors(session_dir: str | Path) -> list[str] | None:
    """Trace files that changed after the trial; ``None`` when the trial is unsealed.

    ``nika.jsonl`` may grow after the seal; ``messages.jsonl`` must not.
    """
    root = Path(session_dir)
    try:
        run_meta = json.loads((root / RUN_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    seal = run_meta.get(TRACE_SEAL_KEY) if isinstance(run_meta, dict) else None
    if not isinstance(seal, dict):
        return None
    failures = []
    for name in TRACE_FILENAMES:
        entry = seal.get(name)
        if not isinstance(entry, dict):
            failures.append(name)
            continue
        size = entry.get("bytes")
        try:
            actual = _read_bytes(root / name)
        except OSError:
            actual = None
        if (
            not isinstance(size, int)
            or actual is None
            or len(actual) < size
            or (len(actual) > size and name not in _APPEND_ONLY_TRACES)
            or hashlib.sha256(actual[:size]).hexdigest() != entry.get("sha256")
        ):
            failures.append(name)
    return failures


def is_finished_session(run_meta: dict) -> bool:
    """Include aborted and failed sessions once teardown is complete."""
    return normalize_session_status(run_meta) != "running"


def normalize_session_status(run_meta: dict) -> SessionStatus:
    """Map ``run.json`` status / end_time into the inspect status chip set."""
    if not isinstance(run_meta, dict):
        raise ValueError("run.json must contain a JSON object")
    raw = str(run_meta.get("status") or "").strip().lower()
    if raw in {"aborted", "interrupted"}:
        return "aborted"
    if raw in {"error", "failed"}:
        return "error"
    if raw == "finished":
        return "finished"
    # Older frontends wrote end_time when the agent returned, before stop.
    if raw == "running" and ENGINE_RECORD_KEY in run_meta:
        return "running"
    if raw == "running" or not raw:
        if run_meta.get("end_time") is not None:
            return "finished"
        return "running"
    # Unknown explicit status with an end_time → treat as finished terminal.
    if run_meta.get("end_time") is not None or raw in _TERMINAL_STATUSES:
        return "finished"
    return "running"


def last_session_error(session_dir: str | Path) -> str | None:
    """Return the last ERROR message recorded in the session's ``nika.jsonl``.

    Lets a supervisor report *why* a session died instead of only that it did.
    Returns None when the log is absent or holds no ERROR record.
    """
    path = Path(session_dir) / SESSION_EVENTS_FILENAME
    try:
        if path.is_symlink() or not path.is_file():
            return None
        lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return None
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict) or record.get("level") != "ERROR":
            continue
        message = str(record.get("message") or "").strip()
        if message:
            return message
    return None


def is_job_run_dir(path: str | Path) -> bool:
    """True when ``path`` is a benchmark job/result root, not a trial session.

    Job folders write ``run.json`` (release/job metadata) plus markers such as
    ``RELEASE.lock.json`` or a ``trials/`` tree.
    Those must not be indexed or closed as lab sessions — especially before any
    nested trial ``run.json`` exists (empty or partial ``trials/``).
    """
    root = Path(path)
    if (root / "trials").is_dir():
        return True
    if (root / "RELEASE.lock.json").is_file():
        return True
    return False


def iter_session_dirs(results_dir: str | Path | None = None) -> list[Path]:
    """Discover session/trial dirs that contain ``run.json``.

    Walks the results tree recursively and keeps only **session leaves**:
    directories with ``run.json`` that are not job/run containers (see
    :func:`is_job_run_dir`).

    Skips ``0_summary`` and hidden directories. Caps depth to avoid runaway walks.
    """
    root = Path(results_dir or RESULTS_DIR)
    if not root.is_dir():
        return []

    skip_names = {"0_summary", "node_modules", "__pycache__"}
    session_dirs: list[Path] = []

    def is_session_leaf(path: Path) -> bool:
        if not (path / RUN_FILENAME).is_file():
            return False
        if is_job_run_dir(path):
            return False
        return True

    def walk(dir_path: Path, depth: int) -> None:
        if depth > 16:
            return
        try:
            entries = sorted(dir_path.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        # Leaderboard exports repeat the trial IDs under their own package
        # identity. Discover them only when that package is the requested root.
        if (
            depth
            and dir_path / "identity.yaml" in entries
            and dir_path / "metadata.yaml" in entries
            and dir_path / "trials" in entries
            and dir_path / RUN_FILENAME not in entries
        ):
            return
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir():
                continue
            name = entry.name
            if name.startswith(".") or name in skip_names:
                continue
            if is_session_leaf(entry):
                session_dirs.append(entry)
                continue
            walk(entry, depth + 1)

    walk(root, 0)
    return session_dirs
