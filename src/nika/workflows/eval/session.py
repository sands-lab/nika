"""Session evaluation: numeric metrics and LLM judge on closed sessions."""

import json
import os
import shutil
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path

from nika.engine_protocol import (
    TRACE_KEYS,
    EngineError,
    LifecycleProtocol,
    Scores,
    TrialHandle,
)
from nika.evaluation.llm_judge import LLMJudge
from nika.evaluation.result_log import (
    EVAL_METRICS_FILENAME,
    MESSAGES_FILENAME,
    SUBMISSION_FILENAME,
)
from nika.evaluation.trace_parser import AgentTraceParser
from nika.evaluator.score_status import is_infra_error_evidence
from nika.evaluator.scoring import SCORING_ID, GradingError
from nika.evaluator.validity import detect_trial_validity
from nika.execution.grading import (
    generic_eval,
    grade_session,
    grade_trial,
    ground_truth_readable,
    read_ground_truth,
)
from nika.utils.logger import bind_session_dir, log_event, system_logger
from nika.utils.session import Session
from nika.utils.session_artifacts import (
    RUN_FILENAME,
    is_finished_session,
    read_json_record,
    write_json_atomic,
)
from nika.utils.session_store import SessionStore
from nika.workflows.benchmark.attempt import (
    TrialChanged,
    store_session_id_for_trial,
    trials_root,
)
from nika.workflows.benchmark.engine_lifecycle import recorded_release, trial_scorer

__all__ = [
    "TrialChanged",
    "build_eval_metrics_payload",
    "eval_metrics_payload",
    "frontend_infra_evidence",
    "generic_eval",
    "grade_trial",
    "run_eval_metrics",
    "run_llm_judge",
    "score_trial",
]

logger = system_logger


def _format_judge_ground_truth(gt: dict) -> str:
    causes = gt.get("root_causes") or []
    if not causes:
        return "No structured root causes (healthy or unlabeled session)."
    lines = ["Structured root causes (resource + fault_type):"]
    for item in causes:
        resource = item.get("resource") or {}
        resource_id = item.get("resource_id") or resource.get("id") or resource
        lines.append(f"- {resource_id} type={item.get('fault_type')}")
    return "\n".join(lines)


def _eval_sessions(
    *,
    session_id: str | None = None,
    result_dir: str | Path | None = None,
    session_dir: str | Path | None = None,
) -> Sequence[tuple[str, Path | None]]:
    """Keep the discovered directory with its session ID for offline evaluation."""
    if session_id is not None:
        return [(session_id, Path(session_dir) if session_dir is not None else None)]

    return Session().closed_session_dirs(result_dir)


def _trace_columns(trace_metrics: dict) -> dict:
    return {key: trace_metrics.get(key) for key in TRACE_KEYS}


def build_eval_metrics_payload(
    *,
    gt: dict | None,
    submission: dict | None,
    trace_metrics: dict,
    infra_evidence: bool = False,
    has_ground_truth: bool | None = None,
) -> tuple[dict, str]:
    """Build metrics payload and resolved ``score_status``.

    Returns ``(payload, score_status)``. Score columns are ``[0, 1]`` or ``null``;
    never ``-1``.
    """
    scores, status, _error = grade_session(
        gt=gt,
        submission=submission,
        infra_evidence=infra_evidence,
        has_ground_truth=has_ground_truth,
    )
    return {**scores, **_trace_columns(trace_metrics)}, status


def frontend_infra_evidence(session_dir: str | Path, infra_evidence: bool) -> bool:
    """Infrastructure evidence the frontend sends with ``score``.

    That is the caller's flag, or an infrastructure failure recorded as the
    trial's ``agent_error`` in ``run.json``.
    """
    if infra_evidence:
        return True
    try:
        run_meta = json.loads(
            (Path(session_dir) / RUN_FILENAME).read_text(encoding="utf-8")
        )
    except (json.JSONDecodeError, OSError):
        return False
    error = run_meta.get("agent_error") if isinstance(run_meta, dict) else None
    return is_infra_error_evidence(error if isinstance(error, str) else None)


def eval_metrics_payload(scores: Scores, session_dir: str | Path) -> dict:
    """Build ``eval_metrics.json`` from the engine's *scores* and the trial's traces.

    The frontend adds token, step, and tool-call counts and validity flags.
    A trial whose ground truth is unreadable keeps null counts and no flags.
    """
    session_dir = Path(session_dir)
    if not ground_truth_readable(session_dir):
        return {**scores.metrics, **_trace_columns({})}
    try:
        trace_metrics = AgentTraceParser(
            trace_path=str(session_dir / MESSAGES_FILENAME)
        ).parse_trace()
    except Exception:  # noqa: BLE001 - traces optional for scoring
        trace_metrics = {}
    payload = {**scores.metrics, **_trace_columns(trace_metrics)}
    payload["validity_flags"] = detect_trial_validity(
        session_dir, score_status=scores.status
    ).flags
    return payload


def _write_eval_metrics(
    session: Session,
    scores: Scores,
    *,
    complete: bool,
    source_dir: Path | None = None,
) -> None:
    """Write ``eval_metrics.json`` and stamp the trial's ``run.json``."""
    expected = getattr(session, "scoring_id", None)
    if expected is not None and expected != scores.scoring_id:
        raise EngineError(
            f"Engine returned scoring_id {scores.scoring_id!r}, "
            f"but trial {session.session_id} requires {expected!r}"
        )
    session_dir = Path(session.session_dir)
    payload = eval_metrics_payload(scores, source_dir or session_dir)
    out_path = session_dir / EVAL_METRICS_FILENAME
    # Keep the engine call and trace parsing outside the registration lock.
    # A slow score must not overwrite a replacement trial, even at the same path.
    with session.store.mutation_lock():
        if not session.closed_run_unchanged():
            raise TrialChanged(f"Session {session.session_id} changed during grading")
        # Resume treats the metrics file as published only when it matches run.json.
        # Stage it first so a serialization failure cannot invalidate a previous grade.
        write_json_atomic(
            out_path,
            payload,
            before_publish=lambda: session.update_run_meta(
                scoring_id=scores.scoring_id,
                score_status=scores.status,
                eval_metrics=payload,
                **({"outcome": "success"} if complete else {}),
            ),
        )
    log_event(
        "eval_metrics_saved",
        f"Wrote numeric eval metrics to {out_path}",
        session_id=session.session_id,
    )
    log_event(
        "eval_publish",
        f"Published evaluation for session {session.session_id}.",
        session_id=session.session_id,
        scenario=getattr(session, "scenario_name", None),
    )


def _closed_session(
    session_id: str,
    *,
    result_dir: str | Path | None = None,
    session_dir: str | Path | None = None,
) -> Session:
    session = Session()
    session.load_closed_session(
        session_id=session_id, result_dir=result_dir, session_dir=session_dir
    )
    bind_session_dir(session.session_dir)
    return session


def _trial_release(path: Path, version: str | None) -> str | None:
    """Recover a trial's benchmark version before opening a fresh scorer."""
    if version:
        return version
    try:
        version = read_ground_truth(path).get("benchmark_version")
    except (json.JSONDecodeError, OSError, GradingError):
        pass
    return version or recorded_release(path)


def score_trial(
    engine: LifecycleProtocol,
    handle: TrialHandle,
    *,
    result_dir: str | Path | None = None,
    infra_evidence: bool = False,
    complete: bool = False,
    expected_record: dict | None = None,
    recovery: bool = False,
) -> Scores:
    """Score a closed trial on *engine* and write its ``eval_metrics.json``.

    The engine grades the answer; the frontend adds the trace statistics and
    validity flags and is the only writer of the file.
    """

    def verify(record: dict) -> None:
        if (
            handle.agent_session_id
            and record.get("agent_session_id") != handle.agent_session_id
        ) or (
            expected_record is not None
            and dict(record, session_dir=str(handle.trial_path))
            != dict(expected_record, session_dir=str(handle.trial_path))
        ):
            raise TrialChanged(f"Trial changed before grading {handle.session_id}")

    try:
        session = _closed_session(
            handle.session_id, result_dir=result_dir, session_dir=handle.trial_path
        )
    except FileNotFoundError:
        # A killed local worker can lose the session before the parent records
        # its non-submission. Only the built-in scorer can settle it locally.
        from nika.benchmark_engine.engine import BenchmarkEngine

        path = handle.trial_path
        record = read_json_record(path / RUN_FILENAME)
        if not record:
            raise
        verify(record)
        # A worker may have recorded the slot ID before the parent assigned
        # its result-root-qualified store key. Verify both the directory and key.
        sid = record.get("session_id", handle.session_id)
        if sid != handle.session_id and not (
            result_dir
            and path.parent == trials_root(Path(result_dir))
            and sid == path.name
            and store_session_id_for_trial(sid, result_dir) == handle.session_id
        ):
            raise
        if (
            record.get("status") == "running"
            or record.get("outcome") != "agent_failed"
            or record.get("scoring_id") not in (None, SCORING_ID)
            or (path / SUBMISSION_FILENAME).exists()
            or (path / EVAL_METRICS_FILENAME).exists()
            or _trial_release(path, record.get("benchmark_version"))
        ):
            raise
        with trial_scorer(path, engine, release=None) as scorer:
            if type(scorer) is not BenchmarkEngine:
                raise
            scores = grade_trial(
                path, infra_evidence=frontend_infra_evidence(path, infra_evidence)
            )
            store = SessionStore()
            with store.mutation_lock():
                if (
                    store.is_running(handle.session_id)
                    or (sid != handle.session_id and store.is_running(sid))
                    or read_json_record(path / RUN_FILENAME) != record
                    or _trial_release(path, record.get("benchmark_version"))
                    or (path / SUBMISSION_FILENAME).exists()
                ):
                    raise TrialChanged(
                        f"Session {handle.session_id} changed during grading"
                    ) from None
                write_json_atomic(
                    path / EVAL_METRICS_FILENAME,
                    {**scores.metrics, **_trace_columns({})},
                    exclusive=True,
                )
            return scores
    verify(session._metadata())
    from nika.benchmark_engine.client import EngineClient

    release = _trial_release(
        handle.trial_path, getattr(session, "benchmark_version", None)
    )
    with ExitStack() as stack:
        grading_dir = Path(session.session_dir)
        grading_handle = handle
        if recovery or (
            not handle.agent_session_id
            and isinstance(engine, EngineClient)
            and engine.container
        ):
            grading_dir = stack.enter_context(_stage_verified_trial(session))
            grading_handle = handle.model_copy(update={"trial_dir": str(grading_dir)})
        scorer = stack.enter_context(
            trial_scorer(
                grading_dir,
                engine,
                handle=grading_handle,
                recovery_source=handle.trial_path if recovery else None,
                release=release,
            )
        )
        if not grading_handle.trial_path.is_absolute():
            grading_handle = grading_handle.model_copy(
                update={"trial_dir": str(grading_handle.trial_path.resolve())}
            )
        return _score_closed_session(
            session,
            grading_handle,
            scorer,
            infra_evidence,
            release=release,
            complete=complete,
            source_dir=grading_dir,
        )


@contextmanager
def _stage_verified_trial(session: Session) -> Iterator[Path]:
    """Copy a verified closed trial privately before isolated grading."""
    from nika.config import cache_dir

    stage_parent = cache_dir() / "regrade"
    stage_parent.mkdir(parents=True, exist_ok=True)
    source = Path(session.session_dir).resolve()
    with tempfile.TemporaryDirectory(prefix="trial-", dir=stage_parent) as tmp:
        staged = Path(tmp) / "trials" / source.name
        with session.store.mutation_lock():
            if not session.closed_run_unchanged():
                raise TrialChanged(
                    f"Session {session.session_id} changed before grading"
                )
            shutil.copytree(source, staged, symlinks=True)
            if not session.closed_run_unchanged():
                raise TrialChanged(
                    f"Session {session.session_id} changed during staging"
                )
        yield staged


def _score_closed_session(
    session: Session,
    handle: TrialHandle,
    engine: LifecycleProtocol,
    infra_evidence: bool,
    *,
    release: str | None,
    complete: bool = False,
    source_dir: Path | None = None,
) -> Scores:
    # Selecting a pinned scorer may take long enough for the slot to reopen.
    with session.store.mutation_lock():
        if (
            not is_finished_session(session._metadata())
            or not session.closed_run_unchanged()
        ):
            raise TrialChanged(f"Unconfirmed teardown for session {handle.session_id}")
    evidence_dir = source_dir or Path(session.session_dir)
    evidence = frontend_infra_evidence(evidence_dir, infra_evidence)
    scores = engine.score(handle, infra_evidence=evidence, release=release)
    _write_eval_metrics(session, scores, complete=complete, source_dir=evidence_dir)
    return scores


def run_eval_metrics(
    *,
    session_id: str | None = None,
    result_dir: str | Path | None = None,
    session_dir: str | Path | None = None,
    infra_evidence: bool = False,
) -> None:
    """Regrade each closed session with its scorer and add trace statistics.

    A session that cannot be scored does not stop the others; the call raises
    after the last one.
    """
    from nika.benchmark_engine.engine import BenchmarkEngine

    targets = _eval_sessions(
        session_id=session_id, result_dir=result_dir, session_dir=session_dir
    )
    local = BenchmarkEngine()
    scorer: LifecycleProtocol = local
    run_key = None
    failed: list[tuple[str, Exception]] = []

    def score_one(sid: str, path: Path | None, engines: ExitStack) -> None:
        nonlocal scorer, run_key
        session = _closed_session(sid, result_dir=result_dir, session_dir=path)
        trial_dir = Path(session.session_dir).resolve()
        # All slots in a run share the engine recorded next to trials/.
        release = _trial_release(trial_dir, getattr(session, "benchmark_version", None))
        if (trial_dir.parent, release) != run_key:
            run_key = None
            engines.close()
            scorer = engines.enter_context(
                trial_scorer(trial_dir, local, release=release)
            )
            run_key = (trial_dir.parent, release)
        handle = TrialHandle(session_id=sid, trial_dir=str(trial_dir))
        _score_closed_session(session, handle, scorer, infra_evidence, release=release)

    with ExitStack() as engines:
        for sid, path in targets:
            try:
                score_one(sid, path, engines)
            except Exception as exc:  # noqa: BLE001 - raised after the last session
                failed.append((sid, exc))
    if len(failed) == 1:
        raise failed[0][1]
    if failed:
        details = "\n".join(f"  {sid}: {exc}" for sid, exc in failed)
        raise RuntimeError(
            f"Could not score {len(failed)} of {len(targets)} sessions:\n{details}"
        ) from failed[0][1]


def run_llm_judge(
    judge_llm_provider: str,
    judge_model: str,
    *,
    session_id: str | None = None,
    result_dir: str | Path | None = None,
) -> None:
    """Run LLM-as-judge only; writes ``llm_judge.json`` under each selected session dir."""
    for sid, path in _eval_sessions(session_id=session_id, result_dir=result_dir):
        _run_llm_judge_one(
            judge_llm_provider,
            judge_model,
            session_dir=path,
            session_id=sid,
            result_dir=result_dir,
        )


def _run_llm_judge_one(
    judge_llm_provider: str,
    judge_model: str,
    *,
    session_id: str,
    result_dir: str | Path | None = None,
    session_dir: Path | None = None,
) -> None:
    session = _closed_session(
        session_id, result_dir=result_dir, session_dir=session_dir
    )

    gt_path = Path(session.session_dir) / "ground_truth.json"
    gt = json.loads(gt_path.read_text())

    trace_path = os.path.join(session.session_dir, MESSAGES_FILENAME)
    logger.info(f"Evaluating session {session.session_id} using LLM-as-Judge.")

    llm_judge = LLMJudge(judge_llm_provider=judge_llm_provider, judge_model=judge_model)
    llm_judge.evaluate_agent(
        ground_truth=_format_judge_ground_truth(gt),
        trace_path=trace_path,
        save_path=f"{session.session_dir}/llm_judge.json",
    )
    judge_path = Path(session.session_dir) / "llm_judge.json"
    if judge_path.exists():
        with session.store.mutation_lock():
            if not session.closed_run_unchanged():
                raise TrialChanged(f"Session {session_id} changed during judging")
            session.update_run_meta(
                llm_judge=json.loads(judge_path.read_text(encoding="utf-8"))
            )
