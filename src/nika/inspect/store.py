"""Per-session artifact loading, stat-keyed caching, RCA re-scoring, and annotations."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agent.protocols import DIAGNOSIS
from nika.agents.sandbox.model_calls import MODEL_CALLS_FILENAME, model_call_metrics
from nika.evaluator.scoring import parse_root_causes
from nika.inspect.adapters import (
    llm_request_durations,
    load_agent_events,
    model_reply_count,
)
from nika.inspect.artifacts import decode_json, iter_jsonl, read_document
from nika.inspect.models import (
    Annotations,
    ArtifactFlags,
    LlmRequestStats,
    RcaMatch,
    ScoresResponse,
    SessionDetail,
    SessionSummary,
)
from nika.inspect.schedule import read_schedule_progress
from nika.utils.session_artifacts import (
    FAILURE_NAMES_KEY,
    RUN_FILENAME,
    flat_trial_record,
    normalize_session_status,
    write_json_atomic,
)

ANNOTATIONS_FILENAME = "annotations.json"

ARTIFACT_FILES = {
    "run": RUN_FILENAME,
    "messages": "messages.jsonl",
    "nika": "nika.jsonl",
    "ground_truth": "ground_truth.json",
    "submission": "submission.json",
    "eval_metrics": "eval_metrics.json",
    "llm_judge": "llm_judge.json",
    "annotations": ANNOTATIONS_FILENAME,
}

# Trajectory search only reads the logs the timeline already shows; the answer
# key and score files are never scanned.
_SEARCHABLE_LOGS = (("agent", "messages.jsonl"), ("nika", "nika.jsonl"))

# Summaries are rebuilt only when a session artifact changes; the viewer
# polls the session list every few seconds.
_SUMMARY_CACHE: dict[tuple[str, str], tuple[tuple, SessionSummary]] = {}
_PARENT_JOB_CACHE: dict[str, tuple[tuple, dict[str, Any] | None]] = {}
_LLM_STATS_CACHE: dict[str, tuple[tuple, LlmRequestStats]] = {}
_CACHE_MAX_ENTRIES = 50_000

_JOB_FILENAMES = (RUN_FILENAME, "RELEASE.lock.json")

# nika.jsonl milestones of env → inject → agent → close → eval, in order.
_STAGE_MILESTONES = {
    "env_start": "inject",
    "agent_start": "agent",
    "agent_end": "teardown",
    "agent_error": "teardown",
    "env_stop": "teardown",
    "session_cleared": "eval",
}
_STAGE_RANK = {"deploy": 0, "inject": 1, "agent": 2, "teardown": 3, "eval": 4}
# messages.jsonl rows written before the agent process emits anything.
_AGENT_BOOT_EVENTS = frozenset(
    {"agent_start", "mcp_config", "prompt", "subprocess_start"}
)
_MESSAGES_TAIL_BYTES = 64 * 1024


def _artifact_flags(session_dir: Path) -> ArtifactFlags:
    return ArtifactFlags(
        **{key: (session_dir / name).is_file() for key, name in ARTIFACT_FILES.items()}
    )


def _rca_match(session_dir: Path, metrics: dict[str, Any]) -> RcaMatch | None:
    """Found / expected / wrong root causes of a scored session (RCA F1's pairs)."""
    rca_f1 = metrics.get("rca_f1")
    # Unscored: null, or ``-1`` in sessions scored before nulls replaced it.
    if not isinstance(rca_f1, (int, float)) or rca_f1 < 0:
        return None
    gt = read_document(session_dir / ARTIFACT_FILES["ground_truth"])
    truth = parse_root_causes(gt) if gt is not None else None
    if truth is None:
        return None
    submission = read_document(session_dir / ARTIFACT_FILES["submission"])
    # An invalid submission scores as no guesses.
    guesses = (parse_root_causes(submission) if submission is not None else None) or []
    truth_pairs = {rc.pair_key() for rc in truth}
    guess_pairs = {rc.pair_key() for rc in guesses}
    return RcaMatch(
        found=len(truth_pairs & guess_pairs),
        expected=len(truth_pairs),
        wrong=len(guess_pairs - truth_pairs),
    )


def _diagnosis_steps(session_dir: Path) -> int | None:
    """Count diagnosis calls from the proxy or the harness timeline."""
    model_calls = session_dir / MODEL_CALLS_FILENAME
    if model_calls.is_file():
        try:
            return model_call_metrics(model_calls)["steps"]
        except (OSError, ValueError, TypeError, AttributeError):
            return None
    if not (session_dir / ARTIFACT_FILES["messages"]).is_file():
        return None
    return model_reply_count(load_agent_events(session_dir), phase=DIAGNOSIS)


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    return None


def _stat_signature(paths: list[Path]) -> tuple:
    """Cheap change token: ``(mtime_ns, size)`` per path, ``None`` if missing."""
    signature: list[tuple[int, int] | None] = []
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            signature.append(None)
            continue
        signature.append((stat.st_mtime_ns, stat.st_size))
    return tuple(signature)


def _cache_put(cache: dict, key: Any, value: Any) -> None:
    if len(cache) >= _CACHE_MAX_ENTRIES:
        cache.clear()
    cache[key] = value


def _load_parent_job(run_root: Path, signature: tuple) -> dict[str, Any] | None:
    """If this session lives under ``…/<run>/trials/<id>``, load run job metadata.

    Memoized per run root: every trial of a run shares the same job file.
    """
    cached = _PARENT_JOB_CACHE.get(str(run_root))
    if cached is not None and cached[0] == signature:
        return cached[1]
    job: dict[str, Any] | None = None
    for name in _JOB_FILENAMES:
        job = read_document(run_root / name)
        if job is not None:
            break
    _cache_put(_PARENT_JOB_CACHE, str(run_root), (signature, job))
    return job


def _aware_iso(value: Any) -> str | None:
    """ISO timestamp with an explicit offset for the browser.

    ``start_time`` / ``end_time`` are written naive in server-local time; the
    browser would read them in its own time zone, so attach the server's.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return str(value)
    return parsed.astimezone().isoformat()


def _start_time(run: dict[str, Any]) -> str | None:
    """``start_time`` is set at injection; sessions that fail during deploy only have ``created_at``."""
    return _aware_iso(run.get("start_time") or run.get("created_at"))


def _last_agent_entry(path: Path) -> dict[str, Any] | None:
    """Last complete JSON row of ``messages.jsonl`` (tail read; logs grow large)."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - _MESSAGES_TAIL_BYTES))
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(tail.rstrip("\n").split("\n")):
        row = decode_json(line)
        if isinstance(row, dict) and isinstance(row.get("event"), str):
            return row
    return None


def _running_stage(session_dir: Path) -> str:
    stage = "deploy"
    for entry in iter_jsonl(session_dir / "nika.jsonl"):
        reached = _STAGE_MILESTONES.get(str(entry.get("event")))
        if reached and _STAGE_RANK[reached] > _STAGE_RANK[stage]:
            stage = reached
    if stage == "inject" and (session_dir / "schedule.json").is_file():
        prepared = any(
            row.get("status") == "started"
            for row in iter_jsonl(session_dir / "schedule-events.jsonl")
        )
        return "schedule: waiting for agent" if prepared else "agent: preparing"
    if stage != "agent":
        return stage
    last = _last_agent_entry(session_dir / "messages.jsonl")
    if last is None:
        return "agent: starting"
    phase = last.get("phase")
    label = f"agent: {phase}" if isinstance(phase, str) and phase else "agent"
    if last.get("event") in _AGENT_BOOT_EVENTS:
        return f"{label} (starting)"
    return label


def _inject_params(run: dict[str, Any]) -> dict[str, str]:
    """Extract human-facing inject/location params from the run fingerprint."""
    fingerprint = run.get("benchmark_fingerprint")
    fp = decode_json(fingerprint) if isinstance(fingerprint, str) else None
    if not isinstance(fp, dict):
        return {}
    inject = fp.get("inject")
    if not isinstance(inject, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in inject.items():
        if value is None or value == "":
            continue
        out[str(key)] = str(value)
    return out


def _benchmark_fields(
    run: dict[str, Any], run_root: Path | None, job: dict[str, Any]
) -> dict[str, Any]:
    def pick(*values: Any) -> Any:
        for value in values:
            if value is not None and value != "":
                return value
        return None

    benchmark_id = pick(run.get("benchmark_id"), job.get("benchmark_id"))
    benchmark_version = pick(run.get("benchmark_version"), job.get("version"))
    benchmark_split = pick(run.get("benchmark_split"), job.get("split"))
    benchmark_run_id = pick(run.get("benchmark_run_id"), job.get("run_id"))
    benchmark_official = pick(
        _as_bool(run.get("benchmark_official")),
        _as_bool(job.get("official")),
    )
    benchmark_n_trials = pick(
        _as_int(run.get("benchmark_n_trials")),
        _as_int(job.get("n_trials")),
    )
    scoring_id = pick(
        run.get("scoring_id"),
        (job.get("scoring") or {}).get("id")
        if isinstance(job.get("scoring"), dict)
        else None,
    )
    case_key = run.get("case_key")
    trial_id = pick(run.get("trial_id"), run.get("session_id"))
    trial_index = _as_int(run.get("trial_index"))

    is_benchmark = bool(
        benchmark_id
        or benchmark_run_id
        or run.get("case_key")
        or run.get("trial_id")
        or run_root is not None
    )

    if benchmark_id and benchmark_version:
        label = f"{benchmark_id}@{benchmark_version}"
    elif benchmark_id:
        label = str(benchmark_id)
    elif run_root is not None:
        label = run_root.name
    elif benchmark_run_id:
        label = str(benchmark_run_id)
    elif is_benchmark:
        label = "Benchmark"
    else:
        label = None

    return {
        "is_benchmark": is_benchmark,
        "case_key": str(case_key) if case_key else None,
        "trial_id": str(trial_id) if trial_id and is_benchmark else None,
        "trial_index": trial_index if is_benchmark else None,
        "benchmark_id": str(benchmark_id) if benchmark_id else None,
        "benchmark_version": str(benchmark_version) if benchmark_version else None,
        "benchmark_split": str(benchmark_split) if benchmark_split else None,
        "benchmark_run_id": str(benchmark_run_id) if benchmark_run_id else None,
        "benchmark_official": benchmark_official,
        "benchmark_n_trials": benchmark_n_trials,
        "scoring_id": str(scoring_id) if scoring_id else None,
        "benchmark_label": label,
    }


def _session_key(session_dir: Path, results_root: Path | None = None) -> str:
    """Relative POSIX path under the results root; falls back to dir name.

    Uses ``absolute()`` (not ``resolve()``) so symlink components under the
    results root are preserved in the key (needed for folder-tree navigation).
    """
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


def summarize_session_dir(
    session_dir: Path, *, results_root: Path | None = None
) -> SessionSummary | None:
    key = (str(session_dir.absolute()), str(results_root or ""))
    watched = [session_dir / name for name in ARTIFACT_FILES.values()]
    watched.append(session_dir / MODEL_CALLS_FILENAME)
    resolved = session_dir.resolve()
    run_root = resolved.parent.parent if resolved.parent.name == "trials" else None
    job_signature = (
        _stat_signature([run_root / name for name in _JOB_FILENAMES])
        if run_root
        else ()
    )
    signature = (resolved, _stat_signature(watched), job_signature)
    cached = _SUMMARY_CACHE.get(key)
    if cached is not None and cached[0] == signature:
        return cached[1]
    run = read_document(session_dir / RUN_FILENAME)
    if run is None:
        return None
    run = flat_trial_record(run)
    session_id = str(run.get("session_id") or session_dir.name)
    status = normalize_session_status(run)
    metrics = read_document(session_dir / "eval_metrics.json") or {}
    failure_names = run.get(FAILURE_NAMES_KEY) or []
    if not isinstance(failure_names, list):
        failure_names = []
    job = _load_parent_job(run_root, job_signature) if run_root else None

    summary = SessionSummary(
        session_id=session_id,
        session_key=_session_key(session_dir, results_root),
        session_dir=str(resolved),
        status=status,
        stage=_running_stage(session_dir) if status == "running" else None,
        lab_name=run.get("lab_name"),
        backend=run.get("backend"),
        scenario_name=run.get("scenario_name"),
        scenario_topo_size=run.get("scenario_topo_size"),
        agent_type=run.get("agent_type"),
        model=run.get("model"),
        llm_provider=run.get("llm_provider"),
        failure_names=[str(p) for p in failure_names if p],
        failure_domain=run.get("failure_domain"),
        inject_params=_inject_params(run),
        start_time=_start_time(run),
        end_time=_aware_iso(run.get("end_time")),
        outcome=run.get("outcome"),
        detection_score=metrics.get("detection_score"),
        rca_f1=metrics.get("rca_f1"),
        rca_match=_rca_match(session_dir, metrics),
        localization_f1=metrics.get("localization_f1"),
        in_tokens=metrics.get("in_tokens"),
        out_tokens=metrics.get("out_tokens"),
        steps=_diagnosis_steps(session_dir),
        tool_calls=metrics.get("tool_calls"),
        tags=load_annotations(session_dir).tags,
        artifacts=_artifact_flags(session_dir),
        **_benchmark_fields(run, run_root, job or {}),
    )
    _cache_put(_SUMMARY_CACHE, key, (signature, summary))
    return summary


def llm_request_stats(session_dir: Path) -> LlmRequestStats:
    """Completed LLM request stats, cached on ``messages.jsonl`` mtime/size."""
    path = session_dir / "messages.jsonl"
    key = str(session_dir.absolute())
    signature = _stat_signature([path])
    cached = _LLM_STATS_CACHE.get(key)
    if cached is not None and cached[0] == signature:
        return cached[1]
    durations = llm_request_durations(load_agent_events(session_dir, slim=False))
    stats = LlmRequestStats(
        n=len(durations),
        sum_ms=sum(durations),
        min_ms=min(durations) if durations else None,
        max_ms=max(durations) if durations else None,
    )
    _cache_put(_LLM_STATS_CACHE, key, (signature, stats))
    return stats


def detail_session_dir(
    session_dir: Path, *, results_root: Path | None = None
) -> SessionDetail | None:
    summary = summarize_session_dir(session_dir, results_root=results_root)
    if summary is None:
        return None
    run = flat_trial_record(read_document(session_dir / RUN_FILENAME) or {})
    return SessionDetail(
        **summary.model_dump(by_alias=False),
        run=run,
        task_description=run.get("task_description"),
        schedule=read_schedule_progress(session_dir),
    )


def is_session_running(session_dir: Path) -> bool:
    run = read_document(session_dir / RUN_FILENAME) or {}
    return normalize_session_status(run) == "running"


def load_scores(session_dir: Path) -> ScoresResponse:
    run = read_document(session_dir / RUN_FILENAME) or {}
    session_id = str(run.get("session_id") or session_dir.name)
    return ScoresResponse(
        session_id=session_id,
        eval_metrics=read_document(session_dir / "eval_metrics.json"),
        ground_truth=read_document(session_dir / "ground_truth.json"),
        submission=read_document(session_dir / "submission.json"),
        llm_judge=read_document(session_dir / "llm_judge.json"),
    )


def _contains_text(value: Any, needle: str) -> bool:
    if isinstance(value, str):
        return needle in value.lower()
    if isinstance(value, dict):
        return any(_contains_text(v, needle) for v in value.values())
    if isinstance(value, list):
        return any(_contains_text(v, needle) for v in value)
    return False


def session_content_hits(session_dir: Path, needle: str) -> list[str]:
    """Timeline event ids whose full log record contains ``needle`` (case-insensitive).

    Ids follow the timeline adapters (``agent-{i}`` / ``nika-{i}``) and match
    the untruncated record, not the slimmed ``raw`` the timeline API returns.
    """
    query = needle.lower().strip()
    if not query:
        return []
    hits: list[str] = []
    for prefix, filename in _SEARCHABLE_LOGS:
        for index, entry in enumerate(iter_jsonl(session_dir / filename)):
            if _contains_text(entry, query):
                hits.append(f"{prefix}-{index}")
    return hits


def load_annotations(session_dir: Path) -> Annotations:
    data = read_document(session_dir / ANNOTATIONS_FILENAME)
    if data is None:
        return Annotations()
    try:
        return Annotations.model_validate(data)
    except ValidationError:
        return Annotations()


def save_annotations(session_dir: Path, annotations: Annotations) -> Annotations:
    """Replace ``annotations.json``; refused while the session is running."""
    if is_session_running(session_dir):
        raise ValueError("Annotations are read-only while the session is running")
    write_json_atomic(
        session_dir / ANNOTATIONS_FILENAME,
        annotations.model_dump(),
        ensure_ascii=False,
    )
    return annotations
