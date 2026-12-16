"""Discover, filter, browse, and serve sessions for the session viewer."""

from __future__ import annotations

import errno
import shutil
from collections import defaultdict
from pathlib import Path
from typing import Any, Literal

from nika.config import resolve_results_root
from nika.inspect.artifacts import decode_json, read_document
from nika.inspect.models import (
    BenchmarkRunSummary,
    RawArtifact,
    RawArtifactData,
    SessionFacets,
    SessionSummary,
)
from nika.inspect.store import (
    _LLM_STATS_CACHE,
    _PARENT_JOB_CACHE,
    _SUMMARY_CACHE,
    ANNOTATIONS_FILENAME,
    ARTIFACT_FILES,
    _rca_match,
    _session_key,
    detail_session_dir,
    is_session_running,
    llm_request_stats,
    load_annotations,
    load_scores,
    save_annotations,
    session_content_hits,
    summarize_session_dir,
)
from nika.utils.session_artifacts import (
    RUN_FILENAME,
    is_job_run_dir,
    iter_session_dirs,
    normalize_session_status,
)

__all__ = [
    "ANNOTATIONS_FILENAME",
    "ARTIFACT_FILES",
    "AmbiguousSessionError",
    "RAW_EXTENSIONS",
    "RAW_MAX_BYTES",
    "_LLM_STATS_CACHE",
    "_PARENT_JOB_CACHE",
    "_SUMMARY_CACHE",
    "_rca_match",
    "aggregate_benchmark_runs",
    "build_session_facets",
    "delete_session_result",
    "detail_session_dir",
    "discover_sessions",
    "filter_sessions",
    "find_session_dir",
    "find_session_dirs",
    "is_session_running",
    "list_browse_entries",
    "list_raw_artifacts",
    "list_selectable_roots",
    "list_sessions",
    "llm_request_stats",
    "load_annotations",
    "load_scores",
    "read_raw_artifact",
    "resolve_results_selection",
    "save_annotations",
    "session_content_hits",
    "summarize_session_dir",
]

# Raw tab: text artifacts at the top of a session dir, listed from disk.
RAW_EXTENSIONS = (".json", ".jsonl", ".txt", ".log", ".md")
# Larger files are cut at this size (whole lines for JSONL / text).
RAW_MAX_BYTES = 16 * 1024 * 1024


class AmbiguousSessionError(ValueError):
    """A bare session id matches more than one session directory."""


def _benchmark_run_key(summary: SessionSummary) -> str:
    if summary.benchmark_run_id:
        return f"run:{summary.benchmark_run_id}"
    if summary.benchmark_id:
        version = summary.benchmark_version or ""
        return f"id:{summary.benchmark_id}@{version}"
    if summary.benchmark_label:
        return f"label:{summary.benchmark_label}"
    return "benchmark"


def aggregate_benchmark_runs(
    sessions: list[SessionSummary],
) -> list[BenchmarkRunSummary]:
    groups: dict[str, list[SessionSummary]] = defaultdict(list)
    for session in sessions:
        if not session.is_benchmark:
            continue
        groups[_benchmark_run_key(session)].append(session)

    runs: list[BenchmarkRunSummary] = []
    for run_key, members in groups.items():
        head = members[0]
        finished = [s for s in members if s.status == "finished"]
        scores = [s.rca_f1 for s in members if s.rca_f1 is not None]
        runs.append(
            BenchmarkRunSummary(
                run_key=run_key,
                label=head.benchmark_label or "Benchmark",
                benchmark_id=head.benchmark_id,
                benchmark_version=head.benchmark_version,
                benchmark_split=head.benchmark_split,
                benchmark_run_id=head.benchmark_run_id,
                benchmark_official=head.benchmark_official,
                agent_type=head.agent_type,
                model=head.model,
                scoring_id=head.scoring_id,
                expected_trials=head.benchmark_n_trials,
                session_count=len(members),
                finished_count=len(finished),
                mean_rca_f1=(sum(scores) / len(scores)) if scores else None,
            )
        )

    runs.sort(key=lambda r: r.label.lower())
    return runs


def find_session_dir(
    session_id: str, *, results_root: Path | None = None
) -> Path | None:
    root = Path(results_root or resolve_results_root()).absolute()
    return find_session_dirs([session_id], results_root=root, skip_ambiguous=False).get(
        session_id
    )


def find_session_dirs(
    keys: list[str], *, results_root: Path, skip_ambiguous: bool
) -> dict[str, Path]:
    """Resolve direct keys first, then scan once for all missing or bare IDs."""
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
        pending[key] = []

    if not pending:
        return found
    for path in iter_session_dirs(root):
        run = read_document(path / RUN_FILENAME) or {}
        for alias in {
            str(run.get("session_id") or path.name),
            path.name,
            _session_key(path, root),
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
            choices = ", ".join(sorted(_session_key(d, root) for d in matches))
            raise AmbiguousSessionError(
                f"Session id {key!r} matches several sessions ({choices}); use the session key"
            )
    return {key: found[key] for key in keys if key in found}


def delete_session_result(session_dir: Path, *, results_root: Path) -> Path:
    """Delete one session result directory under ``results_root``.

    Refuses paths outside the results root and sessions still ``running``.
    Does not touch live labs under ``runtime/``.
    """
    root = Path(results_root).resolve()
    target = Path(session_dir).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError(
            f"Refusing to delete path outside results root: {target}"
        ) from exc
    if target == root:
        raise ValueError("Refusing to delete the results root itself")
    if not target.is_dir():
        raise FileNotFoundError(f"Session directory not found: {target}")
    if not (target / RUN_FILENAME).is_file():
        raise ValueError(f"Not a session directory (missing {RUN_FILENAME}): {target}")
    if is_job_run_dir(target):
        raise ValueError(f"Refusing to delete a benchmark job directory: {target}")
    run = read_document(target / RUN_FILENAME) or {}
    status = normalize_session_status(run)
    if status == "running":
        raise ValueError(
            "Refusing to delete a running session result; stop the session first"
        )
    shutil.rmtree(target)
    return target


def list_selectable_roots(results_root: Path) -> list[dict[str, str]]:
    """List the results root and its immediate child folders that hold sessions."""
    base = Path(results_root).resolve()
    items: list[dict[str, str]] = [
        {
            "id": ".",
            "label": f"{base.name}/ (all)",
            "path": str(base),
        }
    ]
    if not base.is_dir():
        return items
    for child in sorted(base.iterdir(), key=lambda p: p.name.lower()):
        if (
            not child.is_dir()
            or child.name.startswith(".")
            or child.name == "0_summary"
        ):
            continue
        if "/" in child.name or "\\" in child.name or child.name in {".", ".."}:
            continue
        has_sessions = bool(iter_session_dirs(child)) or (child / "trials").is_dir()
        if not has_sessions and not (child / RUN_FILENAME).is_file():
            continue
        items.append(
            {
                "id": child.name,
                "label": child.name,
                # Keep the path under the results root (don't follow symlinks out).
                "path": str(child.absolute()),
            }
        )
    return items


def resolve_results_selection(
    results_root: Path, root_id: str | None, *, allow_outside: bool = True
) -> Path:
    """Resolve a UI-selected folder to a concrete results directory.

    Accepts:
    - ``.`` / empty — the inspect base root
    - an immediate child name under the base (symlink children allowed)
    - a relative path under the base (``..`` rejected)
    - an absolute path to an existing directory (local inspect may leave the
      base root so operators can point at another results tree without restart);
      ``allow_outside=False`` limits absolute paths to the base tree
    """
    base = Path(results_root).resolve()
    raw = str(root_id or "").strip()
    if not raw or raw in {".", ""}:
        return base

    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        resolved = candidate.resolve()
        if not allow_outside:
            try:
                resolved.relative_to(base)
            except ValueError as exc:
                raise ValueError(f"Results folder escapes root: {raw}") from exc
        if not resolved.is_dir():
            raise ValueError(f"Results folder not found: {raw}")
        return resolved

    if ".." in Path(raw).parts:
        raise ValueError(f"Invalid results folder: {raw}")
    # Relative path under the base (may contain `/` for nested folders).
    relative = base / raw
    try:
        relative.absolute().relative_to(base.absolute())
    except ValueError as exc:
        raise ValueError(f"Results folder escapes root: {raw}") from exc
    if not relative.is_dir():
        raise ValueError(f"Results folder not found: {raw}")
    return relative


def list_browse_entries(
    results_root: Path, *, path: str | None = None, allow_outside: bool = True
) -> dict[str, Any]:
    """List immediate child folders for the inspect path browser."""
    base = Path(results_root).resolve()
    active = resolve_results_selection(base, path, allow_outside=allow_outside)
    entries: list[dict[str, Any]] = []
    try:
        children = sorted(active.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        children = []
    for child in children:
        try:
            if not child.is_dir():
                continue
            name = child.name
            if name.startswith(".") or name in {
                "0_summary",
                "node_modules",
                "__pycache__",
            }:
                continue
            if name in {".", ".."}:
                continue
            # Shallow only — avoid walking large trial trees just for a badge.
            has_sessions = (child / RUN_FILENAME).is_file() or (
                child / "trials"
            ).is_dir()
            if not has_sessions:
                for grand in child.iterdir():
                    if grand.is_dir() and (grand / RUN_FILENAME).is_file():
                        has_sessions = True
                        break
        except OSError:
            continue
        entries.append(
            {
                "name": name,
                "path": str(child.absolute()),
                "has_sessions": has_sessions,
            }
        )
    parent: str | None = None
    try:
        parent_path = active.parent
        if parent_path != active and (allow_outside or active != base):
            parent = str(parent_path.absolute())
    except OSError:
        parent = None
    return {
        "path": str(active.absolute()),
        "parent": parent,
        "base_root": str(base),
        "entries": entries,
    }


def discover_sessions(*, results_root: Path | None = None) -> list[SessionSummary]:
    """Load every session summary under the results root."""
    root = Path(results_root or resolve_results_root())
    sessions: list[SessionSummary] = []
    for session_dir in iter_session_dirs(root):
        try:
            summary = summarize_session_dir(session_dir, results_root=root)
        except (OSError, TypeError, ValueError):
            # Skip a session mid-write rather than failing the whole catalog.
            continue
        if summary is not None:
            sessions.append(summary)
    sessions.sort(key=lambda s: s.start_time or s.session_id, reverse=True)
    return sessions


def build_session_facets(sessions: list[SessionSummary]) -> SessionFacets:
    """Collect sorted distinct values for homepage filter dropdowns."""

    def uniq(values: list[str]) -> list[str]:
        return sorted({v for v in values if v}, key=str.lower)

    statuses = sorted({s.status for s in sessions})
    scenarios = uniq([s.scenario_name or "" for s in sessions])
    agents = uniq([s.agent_type or "" for s in sessions])
    models = uniq([s.model or "" for s in sessions])
    failures = uniq([p for s in sessions for p in s.failure_names])
    failure_domains = uniq([s.failure_domain or "" for s in sessions])
    topo_sizes = uniq([s.scenario_topo_size or "" for s in sessions])
    trial_indices = sorted(
        {s.trial_index for s in sessions if s.trial_index is not None}
    )
    return SessionFacets(
        statuses=statuses,
        scenarios=scenarios,
        agents=agents,
        models=models,
        failures=failures,
        failure_domains=failure_domains,
        topo_sizes=topo_sizes,
        trial_indices=trial_indices,
        tags=uniq([t for s in sessions for t in s.tags]),
    )


def filter_sessions(
    sessions: list[SessionSummary],
    *,
    status: Literal["running", "finished", "aborted", "error", "all"] = "all",
    scenario: str | None = None,
    agent: str | None = None,
    model: str | None = None,
    failure: str | None = None,
    failure_domain: str | None = None,
    topo_size: str | None = None,
    trial_index: int | None = None,
    q: str | None = None,
    has_score: bool | None = None,
    tag: str | None = None,
) -> list[SessionSummary]:
    """Filter session summaries for the homepage list."""
    tag_v = tag.strip() if tag else None
    scenario_v = scenario.strip() if scenario else None
    agent_v = agent.strip() if agent else None
    model_v = model.strip() if model else None
    failure_v = failure.strip() if failure else None
    domain_v = failure_domain.strip() if failure_domain else None
    topo_v = topo_size.strip() if topo_size else None
    query = q.lower().strip() if q else None

    out: list[SessionSummary] = []
    for summary in sessions:
        if status != "all" and summary.status != status:
            continue
        if scenario_v and summary.scenario_name != scenario_v:
            continue
        if agent_v and summary.agent_type != agent_v:
            continue
        if model_v and summary.model != model_v:
            continue
        if failure_v and failure_v not in summary.failure_names:
            continue
        if domain_v and summary.failure_domain != domain_v:
            continue
        if topo_v and summary.scenario_topo_size != topo_v:
            continue
        if trial_index is not None and summary.trial_index != trial_index:
            continue
        if has_score is True and summary.rca_f1 is None:
            continue
        if has_score is False and summary.rca_f1 is not None:
            continue
        if tag_v and tag_v not in summary.tags:
            continue
        if query:
            haystack = " ".join(
                [
                    summary.session_id,
                    summary.scenario_name or "",
                    summary.agent_type or "",
                    summary.model or "",
                    summary.failure_domain or "",
                    " ".join(summary.failure_names),
                    " ".join(f"{k} {v}" for k, v in summary.inject_params.items()),
                    summary.case_key or "",
                    summary.trial_id or "",
                    summary.benchmark_id or "",
                    summary.benchmark_version or "",
                    summary.benchmark_split or "",
                    summary.benchmark_run_id or "",
                    summary.benchmark_label or "",
                    summary.scoring_id or "",
                    " ".join(summary.tags),
                ]
            ).lower()
            if query not in haystack:
                continue
        out.append(summary)
    return out


def list_sessions(
    *,
    results_root: Path | None = None,
    status: Literal["running", "finished", "aborted", "error", "all"] = "all",
    scenario: str | None = None,
    agent: str | None = None,
    model: str | None = None,
    failure: str | None = None,
    failure_domain: str | None = None,
    topo_size: str | None = None,
    trial_index: int | None = None,
    q: str | None = None,
    has_score: bool | None = None,
) -> list[SessionSummary]:
    return filter_sessions(
        discover_sessions(results_root=results_root),
        status=status,
        scenario=scenario,
        agent=agent,
        model=model,
        failure=failure,
        failure_domain=failure_domain,
        topo_size=topo_size,
        trial_index=trial_index,
        q=q,
        has_score=has_score,
    )


def _raw_artifact_path(session_dir: Path, filename: str) -> Path | None:
    """Top-level text artifact in ``session_dir``; ``None`` if not servable.

    No subdirectories, and a symlink must resolve to a file inside the session.
    """
    if (
        not filename
        or filename != Path(filename).name
        or filename.startswith(".")
        or not filename.endswith(RAW_EXTENSIONS)
    ):
        return None
    base = session_dir.resolve()
    path = (session_dir / filename).resolve()
    if not path.is_file() or not path.is_relative_to(base):
        return None
    return path


def list_raw_artifacts(session_dir: Path) -> list[RawArtifact]:
    """Servable files in ``session_dir``: known artifacts first, then by name."""
    order = {name: i for i, name in enumerate(ARTIFACT_FILES.values())}
    files: list[RawArtifact] = []
    try:
        entries = list(session_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        path = _raw_artifact_path(session_dir, entry.name)
        if path is None:
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        files.append(RawArtifact(name=entry.name, size=size))
    files.sort(key=lambda f: (order.get(f.name, len(order)), f.name))
    return files


def read_raw_artifact(session_dir: Path, filename: str) -> RawArtifactData:
    path = _raw_artifact_path(session_dir, filename)
    if path is None:
        raise FileNotFoundError(filename)
    size = path.stat().st_size
    with path.open("rb") as handle:
        blob = handle.read(RAW_MAX_BYTES)
    truncated = size > len(blob)
    if truncated and b"\n" in blob:
        # Keep whole lines so the tail of a cut JSONL file still parses.
        blob = blob[: blob.rfind(b"\n") + 1]
    # Live writers may leave a partial UTF-8 sequence or JSON document.
    text = blob.decode("utf-8", errors="replace")
    return RawArtifactData(
        filename=filename,
        data=_parse_raw_text(filename, text),
        size=size,
        truncated=truncated,
    )


def _parse_raw_text(filename: str, text: str) -> Any:
    if filename.endswith((".txt", ".log", ".md")):
        return text
    if filename.endswith(".jsonl"):
        lines: list[Any] = []
        for line in text.split("\n"):
            line = line.strip()
            if not line:
                continue
            lines.append(decode_json(line, fallback={"_raw": line}))
        return lines
    return decode_json(text, fallback={"_raw": text})
