"""Publish an outcome after teardown and grade only the same trial."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Protocol

from nika.engine_protocol import Scores, TrialHandle
from nika.evaluator.score_status import is_infra_error_evidence, resolve_score_status
from nika.utils.lifecycle import LifecycleTrace
from nika.utils.session_artifacts import (
    ENGINE_RECORD_KEY,
    RUN_FILENAME,
    read_json_record,
)
from nika.utils.session_store import SessionStore
from nika.workflows.benchmark.attempt import TrialChanged
from nika.workflows.benchmark.outcomes import RETRYABLE_OUTCOMES
from nika.workflows.benchmark.trial_record import (
    set_trial_outcome as _set_trial_outcome,
)
from nika.workflows.benchmark.trials import has_valid_submission


class _GradeTrial(Protocol):
    def __call__(
        self,
        handle: TrialHandle,
        /,
        *,
        result_dir: str | None,
        expected_record: dict | None,
        infra_evidence: bool,
    ) -> Scores: ...


def publish_and_grade(
    *,
    session_id: str,
    session_dir: Path,
    result_dir: str | None,
    trace: LifecycleTrace,
    error: BaseException | None,
    active_handle: TrialHandle,
    created_at: str | None,
    owner_sid: str,
    outcome: str,
    guard: Callable[[str, Path, dict | None], AbstractContextManager[SessionStore]],
    ensure_messages: Callable[[Path], None],
    grade: _GradeTrial,
) -> str:
    agent_error = str(error) if error is not None else None
    # Preserve the worker's classification for retry handling, but credit
    # an answer that arrived during teardown in the persisted result.
    submitted = outcome == "success"
    recorded = "success" if submitted or has_valid_submission(session_dir) else outcome
    status = "error" if recorded in RETRYABLE_OUTCOMES else "finished"
    score_status = resolve_score_status(
        has_submission=recorded == "success",
        infra_evidence=recorded == "infra_failed"
        or (recorded == "agent_failed" and is_infra_error_evidence(error)),
    )
    stopped = read_json_record(session_dir / RUN_FILENAME)
    with guard(session_id, session_dir, stopped):
        # Frontend records receive their close stamp only after stop or
        # TrialAbsent. Remote labs may never have a local registration.
        # SIGTERM may have already closed this attempt as aborted. The
        # submission determines the outcome independently of that close status.
        if (
            stopped
            and (error is None or ENGINE_RECORD_KEY in stopped)
            and stopped.get("status") not in {"closed", "finished", "aborted", "error"}
        ):
            raise TrialChanged(f"Unconfirmed teardown for session {session_id}")
        expected = _set_trial_outcome(
            session_dir,
            outcome=recorded,
            status=status,
            agent_error=agent_error,
            score_status=score_status,
            session_id=owner_sid,
            agent_session_id=active_handle.agent_session_id,
            created_at=created_at,
            locked=True,
        )
        ensure_messages(session_dir)
    if status == "finished":
        try:
            with trace.stage("grade"):
                grade(
                    active_handle,
                    result_dir=result_dir,
                    expected_record=expected,
                    infra_evidence=score_status == "infra_error",
                )
            # score_trial already persisted the stamped outcome, metrics and index.
            return outcome
        except TrialChanged:
            raise
        except Exception as eval_error:  # noqa: BLE001 - record grading_error below
            label = "success trial" if submitted else "trial"
            print(
                f"WARNING: could not write eval metrics for {label} {session_id}: {eval_error}"
            )

    # The scorer can take long enough for a different owner to claim the slot.
    # Check again even when the engine raised before returning a grade.
    with guard(session_id, session_dir, expected) as store:
        if status == "finished" and not (session_dir / "eval_metrics.json").exists():
            if not submitted and has_valid_submission(session_dir):
                recorded = "success"
            _set_trial_outcome(
                session_dir,
                outcome=recorded,
                score_status="grading_error",
                session_id=owner_sid,
                agent_session_id=active_handle.agent_session_id,
                created_at=created_at,
                locked=True,
            )
        # Retryable or ungraded trials still need an index update. The outcome
        # on disk is authoritative even if the index is unavailable.
        try:
            row = read_json_record(session_dir / RUN_FILENAME)
            if row:
                store.index_closed_run(
                    session_id, dict(row, session_dir=str(session_dir))
                )
        except Exception as exc:  # noqa: BLE001 - disk outcome is authoritative
            print(f"WARNING: could not update trial index for {session_id}: {exc}")
    return outcome
