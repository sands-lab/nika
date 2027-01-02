"""Trial layout: one ``result_dir`` = one run with ``trials/{case}__tNN/``."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from pydantic import TypeAdapter, ValidationError

from agent.runtime.contract import MESSAGES_FILENAME
from nika.engine_protocol import ScoreValue, TaskInfo
from nika.task_identity import (
    index_rows_by_task_id,
    parse_task_selector,
    task_label,
)
from nika.utils.session_artifacts import (
    is_artifact_id,
    read_json_record,
    update_run_json,
)
from nika.workflows.benchmark import attempt
from nika.workflows.benchmark.outcomes import (
    COUNTED_OUTCOMES,
    KNOWN_OUTCOMES,
    RETRYABLE_OUTCOMES,
    agent_demonstrably_started,
)
from nika.workflows.benchmark.resume import (
    MovedSlot,
    UnsafeSlot,
    cleanup_benchmark_session,
    observed_trial_record,
    read_trial_slot,
    trial_slot_record,
)

TRIALS_DIRNAME = attempt.TRIALS_DIRNAME
store_session_id_for_trial = attempt.store_session_id_for_trial
trials_root = attempt.trials_root
_NUMERIC_METRICS = TypeAdapter(dict[str, ScoreValue])


def trial_dirname(case_key: str, trial_index: int) -> str:
    if not is_artifact_id(case_key):
        raise ValueError(f"Expected a single task ID, got {case_key!r}")
    if trial_index < 1:
        raise ValueError("trial_index must be >= 1")
    return f"{case_key}__t{trial_index:02d}"


def trial_dir(result_dir: Path, case_key: str, trial_index: int) -> Path:
    return trials_root(result_dir) / trial_dirname(case_key, trial_index)


@dataclass(frozen=True)
class Trial:
    """One deterministic (case, trial_index) execution unit.

    A release trial carries its benchmark engine's ``task`` and no ``row``,
    except when the in-process engine deploys a Firecracker lab image.
    Other trials carry the task row they send to the engine.
    """

    case_index: int
    trial_index: int
    row: dict[str, Any] | None
    case_key: str
    trial_id: str
    task: TaskInfo | None = None
    engine_vm: dict[str, Any] | None = None

    @property
    def label(self) -> str:
        if self.task is not None:
            label = self.task.label
        else:
            assert self.row is not None
            label = task_label(self.row)
        return f"{label} t{self.trial_index:02d}"


def expand_trials(
    rows: list[dict[str, Any]],
    n_trials: int,
) -> list[Trial]:
    """Expand cases × trials in trial-major order: all t01, then all t02, …

    The benchmark runner schedules from this list, so round 1 finishes across
    cases before round 2 starts (subject to ``batch_size`` / admission).
    """
    return _expand(
        [(key, row, None) for key, row in index_rows_by_task_id(rows).items()],
        n_trials=n_trials,
    )


def expand_task_trials(
    tasks: list[TaskInfo],
    n_trials: int,
    *,
    rows: dict[str, dict[str, Any]] | None = None,
) -> list[Trial]:
    """Expand a release's tasks × trials in the order of ``expand_trials``.

    *rows* maps task IDs to rows when the trials need them.
    """
    return _expand(
        [(task.task_id, (rows or {}).get(task.task_id), task) for task in tasks],
        n_trials=n_trials,
    )


def _expand(
    cases: list[tuple[str, dict[str, Any] | None, TaskInfo | None]], *, n_trials: int
) -> list[Trial]:
    if n_trials < 1:
        raise ValueError("n_trials must be >= 1")
    return [
        Trial(
            case_index=case_index,
            trial_index=trial_index,
            row=row,
            case_key=case_key,
            trial_id=trial_dirname(case_key, trial_index),
            task=task,
        )
        for trial_index in range(1, n_trials + 1)
        for case_index, (case_key, row, task) in enumerate(cases)
    ]


def select_trials(trials: list[Trial], selectors: list[str]) -> list[Trial]:
    """Filter expanded trials by ``task_id`` and/or ``{task_id}__tNN`` selectors.

    Preserves ``trials`` order (trial-major from ``expand_trials``). Multiple
    case-level ``--task-id`` values must not collapse back to case-major.
    """
    if not selectors:
        return list(trials)
    # Both selectors refer to this same grid. Matching by (task, index)
    # also preserves expansion order when selectors overlap.
    slots = {(t.case_key, i) for t in trials for i in (None, t.trial_index)}
    selected = set()
    for raw in selectors:
        key = parse_task_selector(raw)
        if key not in slots:
            raise ValueError(f"Unknown task id {raw!r}")
        selected.add(key)
    return [
        trial
        for trial in trials
        if (trial.case_key, None) in selected
        or (trial.case_key, trial.trial_index) in selected
    ]


def has_valid_submission(session_dir: str | Path) -> bool:
    """True when ``submission.json`` (written by MCP ``submit()``) is a JSON object.

    A valid submission means the agent finished its task, so the trial is a
    ``success`` regardless of what happened afterwards (agent timeout during
    teardown, sandbox cleanup error, worker kill before metrics).
    """
    status_path = Path(session_dir) / "schedule-status.json"
    if status_path.exists():
        status = read_json_record(status_path)
        if not status or status.get("completed") is not True or status.get("error"):
            return False
    return read_json_record(Path(session_dir) / "submission.json") is not None


def is_valid_trial(session_dir: str | Path) -> bool:
    """Count residual infra errors for pack to reject. Resume retries them."""
    return counted_trial_record(Path(session_dir)) is not None


def trial_outcome(session_dir: str | Path) -> str | None:
    """Return the stamped ``outcome`` when present, else ``None``."""
    run_meta = read_json_record(Path(session_dir) / "run.json")
    if run_meta is None:
        return None
    outcome = run_meta.get("outcome")
    return str(outcome) if outcome else None


def trial_ready(session_dir: str | Path) -> bool:
    """True once the engine's ``begin`` returned: the agent got a valid task.

    The trial loop records ``ready`` in ``run.json``, so a parent process can
    triage a worker that died without reading the engine's ground truth.
    """
    run_meta = read_json_record(Path(session_dir) / "run.json")
    return bool(run_meta and run_meta.get("ready") is True)


def is_finalized_failure(session_dir: str | Path) -> bool:
    """True when the worker already stamped a known failure outcome.

    Includes retryable ``endpoint_failed`` / ``infra_failed`` so parents do not
    overwrite them with a counted ``agent_failed`` after a non-zero worker exit.
    """
    outcome = trial_outcome(session_dir)
    return outcome in KNOWN_OUTCOMES - {"success"}


def heal_trial_outcome(session_dir: str | Path, *, verbose: bool = False) -> bool:
    """Restore interrupted grading or infer an outcome for a finished trial."""
    return (
        counted_trial_record(Path(session_dir), heal=True, verbose=verbose) is not None
    )


def counted_trial_record(
    path: Path, *, heal: bool = False, verbose: bool = False
) -> dict[str, Any] | None:
    """Validate artifacts and return the same run record for resume decisions."""
    record = trial_slot_record(path) if heal else read_json_record(path / "run.json")
    return _inspect_trial(path, record, heal=heal, verbose=verbose).record


def _valid_grade(path: Path, record: dict[str, Any]) -> bool:
    """Check both copies when present. Reject booleans even though True == 1."""
    metrics = read_json_record(path / "eval_metrics.json")
    if metrics is None:
        return False
    embedded = record.get("eval_metrics", metrics)
    if metrics != embedded:
        return False
    copies = (metrics,) if embedded is metrics else (metrics, embedded)
    try:
        for values in copies:
            _NUMERIC_METRICS.validate_python(
                {k: v for k, v in values.items() if k != "validity_flags"}
            )
    except ValidationError:
        return False
    return True


class _TrialCheck(NamedTuple):
    record: dict[str, Any] | None = None
    # A failed repair must not be mistaken for permission to retry the agent.
    keep_pending: bool = False


def _inspect_trial(
    path: Path, run_meta: dict[str, Any] | None, *, heal: bool, verbose: bool
) -> _TrialCheck:
    from nika.workflows.benchmark.display import vprint

    if not run_meta or run_meta.get("status") != "finished":
        return _TrialCheck()
    outcome = run_meta.get("outcome")
    if outcome is not None and (
        not isinstance(outcome, str) or outcome in RETRYABLE_OUTCOMES
    ):
        return _TrialCheck()
    infer = outcome not in COUNTED_OUTCOMES
    if infer and not heal:
        return _TrialCheck()

    submitted = (infer or outcome == "success") and has_valid_submission(path)
    if outcome == "success" and not submitted:
        return _TrialCheck()
    if (
        not (path / MESSAGES_FILENAME).is_file()
        or not (path / "ground_truth.json").is_file()
    ):
        return _TrialCheck()

    # Without a submission or a recorded failure, activity alone is not
    # enough to count a zero. The previous attempt must have produced a grade.
    if (
        infer
        and not submitted
        and (
            not (path / "eval_metrics.json").is_file()
            or not agent_demonstrably_started(path)
        )
    ):
        return _TrialCheck()
    if not _valid_grade(path, run_meta):
        if not heal or not run_meta.get("session_id"):
            return _TrialCheck(keep_pending=heal)
        from nika.benchmark_engine import benchmark_engine
        from nika.engine_protocol import TrialHandle
        from nika.workflows.eval.session import score_trial

        handle = TrialHandle(
            session_id=run_meta["session_id"],
            trial_dir=str(path),
            agent_session_id=run_meta.get("agent_session_id"),
        )
        try:
            score_trial(
                benchmark_engine(), handle, expected_record=run_meta, recovery=True
            )
        except Exception as exc:  # noqa: BLE001 - keep pending when grading fails
            print(f"Could not grade {handle.session_id}: {exc}")
            return _TrialCheck(keep_pending=True)
    elif not infer:
        return _TrialCheck(run_meta)

    if infer:
        from nika.evaluator.score_status import (
            SCORE_STATUSES,
            infer_score_status_from_artifacts,
        )
        from nika.utils.session_store import SessionStore

        inferred = "success" if submitted else "agent_failed"

        def stamp(meta: dict[str, Any]) -> bool | None:
            if any(
                meta.get(k) != run_meta.get(k)
                for k in (
                    "session_id",
                    "agent_session_id",
                    "created_at",
                    "status",
                    "outcome",
                )
            ):
                return False
            if meta.get("score_status") not in SCORE_STATUSES:
                meta["score_status"] = infer_score_status_from_artifacts(
                    has_submission=submitted, run_meta=meta
                )
            meta["outcome"] = inferred

        try:
            with SessionStore().mutation_lock():
                current = trial_slot_record(path)
                if not current or any(
                    current.get(field) != run_meta.get(field)
                    for field in (
                        "session_id",
                        "agent_session_id",
                        "created_at",
                        "status",
                        "outcome",
                    )
                ):
                    return _TrialCheck(keep_pending=True)
                if not update_run_json(path, stamp):
                    return _TrialCheck(keep_pending=True)
        except OSError as exc:
            print(f"Could not save {path.name} outcome: {exc}")
            return _TrialCheck(keep_pending=True)
        vprint(verbose, f"Healed trial outcome={inferred} under {path}")
    # Recheck the complete pair, including a scorer's infrastructure verdict.
    record = counted_trial_record(path)
    return _TrialCheck(record, keep_pending=record is None)


def _report_retained(retained: list[str]) -> None:
    if retained:
        print(
            f"Skipped {len(retained)} trial slot(s) that could not be cleaned; "
            f"resolve the cleanup warnings before resuming: "
            f"{', '.join(retained)}"
        )


def trial_complete(record: dict[str, Any] | None) -> bool:
    """Resume and live progress exclude infrastructure errors even if pack can read them."""
    return record is not None and record.get("score_status") != "infra_error"


class TrialScan(NamedTuple):
    # Slots retained after cleanup failure are pending but cannot run this pass.
    pending_count: int
    runnable: list[int]


def scan_trials(
    *,
    trials: list[Trial],
    result_dir: str | Path,
    resume: bool,
    verbose: bool = False,
    announce: bool = True,
    mutate: bool = True,
    completed_indices: set[int] | None = None,
    explained: set[str] | None = None,
) -> TrialScan:
    """Count unfinished slots and identify which ones can run this pass.

    Add completed indices to ``completed_indices`` when the caller needs labels.
    Blocked slots are neither completed nor runnable. Share ``explained``
    between the scans of one launch to print each reason once.

    When ``announce`` is False, skip resume/clear summary lines (used for
    internal re-scans during a run so the CLI is not spammed).

    When ``mutate`` is False, only classify slots (for preflight plan /
    confirmation) — do not clear ``--no-resume`` dirs or clean incomplete
    resume slots.
    """
    retained: list[str] = []
    results_root = Path(result_dir)
    total = len(trials)
    if mutate:
        try:
            trials_root(results_root).mkdir(parents=True, exist_ok=True)
        except FileExistsError:
            _report_retained([trial.trial_id for trial in trials])
            return TrialScan(total, [])

    action = "cleaning retryable trial" if resume else "clearing slot (--no-resume)"
    runnable: list[int] = []
    completed = 0
    cleaned = 0

    for index, trial in enumerate(trials):
        path = trial_dir(results_root, trial.case_key, trial.trial_index)

        blocked: UnsafeSlot | None = None
        try:
            run_meta = read_trial_slot(path)
        except MovedSlot as exc:
            # A finished trial still counts after its results are moved.
            blocked, run_meta = exc, read_json_record(path / "run.json") or {}
        except UnsafeSlot as exc:
            blocked, run_meta = exc, {}
        if resume and run_meta:
            check = _inspect_trial(
                path, run_meta, heal=mutate and blocked is None, verbose=verbose
            )
            if check.keep_pending:
                print(f"Kept {trial.trial_id} pending. Resume to retry recovery.")
                continue
            if trial_complete(check.record):
                completed += 1
                if completed_indices is not None:
                    completed_indices.add(index)
                if verbose:
                    print(
                        f"{trial.label} {trial.trial_id} skip (already complete: {path})"
                    )
                continue

        if blocked is not None:
            if explained is None or trial.trial_id not in explained:
                print(f"Cannot reuse {path}: {blocked}")
            if explained is not None:
                explained.add(trial.trial_id)
            retained.append(trial.trial_id)
            continue

        if mutate and path.exists():
            if verbose:
                print(f"{trial.label} {trial.trial_id} {action}")
            session_id = run_meta.get("session_id") or store_session_id_for_trial(
                trial.trial_id, results_root
            )
            with observed_trial_record(path, run_meta):
                if not session_id or not cleanup_benchmark_session(session_id, path):
                    retained.append(trial.trial_id)
                    continue
            cleaned += 1

        runnable.append(index)

    remaining = total - completed
    if announce and resume:
        if completed and remaining:
            print(
                f"Resuming run: {completed}/{total} trials complete, "
                f"{remaining} remaining under {results_root}"
            )
        elif not remaining:
            print(f"All {total} trial(s) already complete under {results_root}")
    if cleaned and not verbose:
        if resume:
            print(f"Cleaned {cleaned} incomplete trial slot(s)")
        elif announce:
            print(f"Cleared {cleaned} existing trial slot(s) (--no-resume)")
    _report_retained(retained)

    return TrialScan(remaining, runnable)
