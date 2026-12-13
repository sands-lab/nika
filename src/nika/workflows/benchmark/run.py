"""Batch or single-case benchmark runs (env → inject → agent → eval)."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_futures
from contextlib import ExitStack, nullcontext
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from nika.config import BENCHMARK_DIR, resolve_results_root
from nika.evaluator.result_log import MESSAGES_FILENAME
from nika.net_env.net_env_pool import (
    resolve_scenario_id,
    resolve_scenario_topo_size,
    scenario_requires_topo_size,
)
from nika.problems.compat import is_task_release
from nika.problems.registry import get_problem_class, get_problem_instance
from nika.firecracker import firecracker_enabled
from nika.firecracker.case import wants_case_image
from nika.firecracker.engine import engine_variant
from nika.firecracker.schedule import (
    clean_after_run,
    group_by_variant,
    hugepage_need_mib,
    hugepage_pool_mib,
    prebuild_images,
    trial_variant,
)
from nika.firecracker.trial import (
    TrialLab,
    active_trial_lab,
    reap_orphan_trials,
    release_trial,
)
from nika.benchmark_engine import (
    benchmark_engine,
    engine_checks_fault_presence,
    release_engine,
    stop_recorded_trial,
)
from nika.benchmark_engine.protocol import (
    AgentAccess,
    EngineError,
    TrialHandle,
    TrialRequest,
)
from nika.benchmark_engine.tasks import release_task_rows
from nika.utils.lifecycle import (
    LifecycleTrace,
    close_open_stages,
    run_id_of,
)
from nika.utils.session import Session
from nika.utils.session_artifacts import (
    RUN_FILENAME,
    last_session_error,
    normalize_session_status,
    seal_traces,
    update_run_json,
    write_json_atomic,
)
from nika.utils.session_store import SessionStore
from nika.workflows.agent.run import start_agent
from nika.workflows.benchmark.trial_record import (
    TrialRecord,
    engine_record,
    record_failed_start,
    stop_trial,
)
from nika.workflows.benchmark.admit import (
    CLASS_LIGHT,
    pick_admissible,
    resource_class,
    tier_limits,
)
from nika.workflows.benchmark.display import (
    BenchmarkProgress,
    OutputMode,
    RunPlan,
    apply_worker_warning_env,
    confirm_release_drift,
    confirm_run,
    print_deferred_warnings,
    print_dashboard_link,
    print_inspect_hint,
    print_run_plan,
    quiet_third_party_logging,
    read_trial_metrics,
    vprint,
)
from nika.workflows.benchmark.healthy import (
    is_healthy_case,
)
from nika.workflows.benchmark.isp_options import ISP_DEPLOY_KEYS
from nika.workflows.benchmark.load_config import load_benchmark_input
from nika.workflows.benchmark.multi_fault import (
    nested_inject_map,
    row_problems,
)
from nika.workflows.benchmark.outcomes import (
    COUNTED_OUTCOMES,
    RETRYABLE_OUTCOMES,
    classify_trial_failure,
    is_signal_exit_code,
)
from nika.evaluator.score_status import (
    is_infra_error_evidence,
    resolve_score_status,
    scores_for_status,
)
from nika.workflows.benchmark.official_release import (
    describe_drift,
    official_release_drift,
)
from nika.workflows.benchmark.release import (
    RUN_CONFIG_FILENAME,
    BenchmarkRelease,
    ReleaseError,
    SplitName,
    build_job_metadata,
    build_run_identity,
    check_run_settings,
    collect_images_for_cases,
    load_release,
    load_run_config,
    normalize_split,
    ensure_release_images,
    release_fields_for_session,
    releases_dir,
    verify_engine,
    verify_task_list,
    write_job_metadata,
)
from nika.workflows.benchmark.resume import benchmark_row_from_case
from nika.workflows.benchmark.run_progress import (
    run_display_name,
    update_progress,
    write_progress,
)
from nika.workflows.benchmark.trials import (
    Trial,
    expand_task_trials,
    expand_trials,
    has_valid_submission,
    heal_trial_outcome,
    is_finalized_failure,
    is_valid_trial,
    merge_run_config,
    parse_task_selector,
    scan_trials,
    select_trials,
    store_session_id_for_trial,
    trial_dir,
    trial_outcome,
    trial_ready,
)
from nika.workflows.eval.session import score_trial
from nika.workflows.session.close import close_session


def _maybe_start_inspect(
    results_root: Path, *, output_mode: OutputMode = "human"
) -> str | None:
    """Best-effort background inspect for interactive human (TTY) runs."""
    import sys

    if output_mode != "human" or not sys.stdout.isatty():
        return None
    try:
        from nika.inspect.serve import start_inspect_background

        return start_inspect_background(result_dir=results_root)
    except Exception as exc:  # noqa: BLE001 - advisory; never fail the run
        print(f"WARNING: could not start nika inspect: {exc}")
        return None


_BENCHMARK_DONE_PREFIX = "benchmark_done "

_ISP_BANNER_LABELS = {
    "topo": "Topo",
    "igp": "IGP",
    "bgp_mode": "BGP",
    "rpki": "RPKI",
    "backend": "Backend",
    "device_profile": "Device",
}

# Worker processes for timed/isolated trials. Ctrl+C reaches only the main
# thread, so ThreadPoolExecutor workers blocked in ``Process.join`` never see
# KeyboardInterrupt — the parent must terminate these explicitly.
_active_trial_procs: set[Any] = set()
_active_trial_procs_lock = threading.Lock()
# Set while the parent is stopping workers (Ctrl+C or --abort-on-error) so pool
# threads do not stamp killed trials as counted outcomes (slot stays retryable).
_interrupt_cleanup_active = False
# How long the parent waits for workers to close their own labs.
_WORKER_INTERRUPT_GRACE_SEC = 60


def _is_user_interrupt(exc: BaseException) -> bool:
    return isinstance(exc, (KeyboardInterrupt, SystemExit))


def _register_trial_proc(proc: Any) -> None:
    with _active_trial_procs_lock:
        _active_trial_procs.add(proc)


def _unregister_trial_proc(proc: Any) -> None:
    with _active_trial_procs_lock:
        _active_trial_procs.discard(proc)


def _is_alive(proc: Any) -> bool:
    return bool(getattr(proc, "is_alive", lambda: False)())


def _stop_worker(proc: Any, *, grace_sec: float = _WORKER_INTERRUPT_GRACE_SEC) -> None:
    """SIGTERM one worker, let its cleanup (lab undeploy) run, then SIGKILL."""
    if not _is_alive(proc):
        return
    proc.terminate()
    proc.join(grace_sec)
    if _is_alive(proc):
        proc.kill()
        proc.join(5)


def _terminate_active_trial_workers(*, signal_first: bool = False) -> None:
    """Let in-flight trial workers undeploy, then SIGTERM/SIGKILL stragglers.

    After Ctrl+C the terminal already delivered SIGINT to every worker, so the
    parent only waits. ``signal_first`` (``--abort-on-error``) sends SIGTERM
    first; the worker's SIGTERM handler runs the same cleanup.
    """
    global _interrupt_cleanup_active
    _interrupt_cleanup_active = True
    with _active_trial_procs_lock:
        procs = list(_active_trial_procs)
    alive = [p for p in procs if _is_alive(p)]
    if alive:
        if signal_first:
            for proc in alive:
                try:
                    proc.terminate()
                except Exception:  # noqa: BLE001 - best effort
                    pass
        # SIGKILL mid-undeploy leaks half-removed labs; give cleanup time.
        print(
            f"Waiting up to {_WORKER_INTERRUPT_GRACE_SEC}s for {len(alive)} trial "
            "worker(s) to undeploy their labs (Ctrl+C again to skip)…"
        )
        deadline = time.monotonic() + _WORKER_INTERRUPT_GRACE_SEC
        try:
            for proc in alive:
                proc.join(max(0.0, deadline - time.monotonic()))
        except KeyboardInterrupt:
            pass
    for proc in procs:
        try:
            _stop_worker(proc, grace_sec=10)
        except Exception:  # noqa: BLE001 - best effort
            pass
        finally:
            _unregister_trial_proc(proc)


def _session_belongs_to_result_dir(
    *,
    session_id: str,
    session_dir: str | Path | None,
    result_root: Path,
) -> Path | None:
    """Return the session_dir path when this running session is part of the run.

    When the running record has an explicit ``session_dir``, only match if it
    lives under ``result_root``. Do not fall back to ``trials/{session_id}`` in
    that case — deterministic trial ids are shared across concurrent runs.
    """
    if session_dir:
        try:
            resolved = Path(session_dir).resolve()
            # Job result roots share run.json with trials/; equality is not a
            # trial session (Path.is_relative_to is true for the path itself).
            if resolved != result_root and resolved.is_relative_to(result_root):
                return resolved
        except (OSError, RuntimeError, ValueError):
            pass
        return None
    trial_path = result_root / "trials" / session_id
    if trial_path.is_dir():
        return trial_path.resolve()
    legacy = result_root / session_id
    if legacy.is_dir() and legacy.resolve() != result_root:
        return legacy.resolve()
    return None


def cleanup_benchmark_interrupt(
    result_dir: str | Path | None, *, signal_workers: bool = False
) -> int:
    """Undeploy labs for running sessions under ``result_dir`` after Ctrl+C.

    Stops isolated trial workers first so they cannot race with undeploy
    (``signal_workers`` sends them SIGTERM, for ``--abort-on-error``), then
    closes every still-running session whose artifacts live under this run.
    Marks each closed trial ``run.json`` as ``status=aborted`` so inspect can
    distinguish Ctrl+C from a normal finish.

    Also rewrites incomplete trial dirs under ``result_dir/trials`` that a
    worker already cleared as ``finished`` (race with ``clear_session``) so
    inspect does not show a clean finish for a mid-run stop.

    Returns how many sessions close was attempted for.
    """
    _terminate_active_trial_workers(signal_first=signal_workers)
    if result_dir is None:
        return 0
    result_root = Path(result_dir).resolve()
    closed = 0
    try:
        running = SessionStore().list_running_sessions()
    except Exception as list_error:  # noqa: BLE001 - still try nothing
        print(f"WARNING: could not list running sessions after interrupt: {list_error}")
        running = []

    for row in running:
        session_id = str(row.get("session_id") or "")
        if not session_id:
            continue
        matched = _session_belongs_to_result_dir(
            session_id=session_id,
            session_dir=row.get("session_dir"),
            result_root=result_root,
        )
        if matched is None:
            # Job result roots were historically indexed as sessions named after
            # the folder (e.g. results/claude → session_id=claude). Clear the
            # orphan index row; do not touch job run.json or undeploy.
            raw_dir = row.get("session_dir")
            if not raw_dir:
                continue
            try:
                if Path(raw_dir).resolve() != result_root:
                    continue
            except (OSError, RuntimeError, ValueError):
                continue
            try:
                close_session(
                    session_id=session_id,
                    undeploy=False,
                    session_dir=result_root,
                )
                closed += 1
            except Exception as cleanup_error:  # noqa: BLE001 - best effort
                print(
                    f"WARNING: could not clear orphan session index entry "
                    f"{session_id}: {cleanup_error}"
                )
            continue
        try:
            # The run's engine tears the trial down, as it deployed it.
            stop_trial(
                benchmark_engine(),
                _trial_handle(session_id, matched),
                status="aborted",
            )
            _mark_session_aborted(matched)
            closed += 1
            print(f"cleaned up interrupted session {session_id} (lab undeployed)")
        except Exception as cleanup_error:  # noqa: BLE001 - best effort
            print(
                f"WARNING: could not clean up interrupted session "
                f"{session_id}: {cleanup_error}"
            )
    closed += _abort_incomplete_trials(result_root)
    return closed


def _abort_incomplete_trials(result_root: Path) -> int:
    """Stamp aborted on incomplete trials left as finished by worker clear.

    Skips counted ``success`` / ``agent_failed`` slots. Returns how many
    trial dirs were rewritten.
    """
    trials_root = result_root / "trials"
    if not trials_root.is_dir():
        return 0
    rewritten = 0
    try:
        children = list(trials_root.iterdir())
    except OSError:
        return 0
    for trial_dir_path in children:
        if not trial_dir_path.is_dir():
            continue
        run_path = trial_dir_path / RUN_FILENAME
        if not run_path.is_file():
            continue
        try:
            run_meta = json.loads(run_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if not isinstance(run_meta, dict):
            continue
        if is_valid_trial(trial_dir_path):
            continue
        outcome = str(run_meta.get("outcome") or "")
        if outcome in COUNTED_OUTCOMES:
            continue
        if normalize_session_status(run_meta) == "aborted":
            continue
        _mark_session_aborted(trial_dir_path)
        rewritten += 1
    return rewritten


def _mark_session_aborted(session_dir: Path) -> None:
    """Stamp ``run.json`` as aborted after Ctrl+C cleanup (overrides finished)."""
    close_open_stages(session_dir, "aborted")

    def _abort(run_meta: dict[str, Any]) -> None:
        run_meta["status"] = "aborted"
        if not run_meta.get("outcome"):
            run_meta["outcome"] = "aborted"

    update_run_json(session_dir, _abort)


def default_benchmark_yaml_path() -> str:
    return str(BENCHMARK_DIR / "working" / "pool")


def _start_progress_monitoring() -> bool:
    """Export this run's progress to Prometheus when observability is on."""
    from nika.metrics.stack import start_monitoring

    try:
        return start_monitoring()
    except Exception as exc:  # noqa: BLE001 - monitoring is optional
        print(f"WARNING: benchmark progress monitoring unavailable: {exc}")
        return False


def _share_dashboard(
    run_id: str,
    results_root: Path,
    *,
    run_name: str,
    monitoring: bool,
    output_mode: OutputMode,
) -> str | None:
    """Open the run's public dashboard link when ``nika.metrics.share`` is on."""
    from datetime import timezone

    from nika.run_config.loader import get_run_config

    if not get_run_config().nika.metrics.share.enabled:
        return None
    if not monitoring:
        print(
            "WARNING: nika.metrics.share is enabled but observability is off; "
            "run `nika observability on` to get a dashboard link."
        )
        return None
    from nika.metrics.share import share_run

    try:
        record = share_run(
            run_id,
            results_root,
            started_at=datetime.now(timezone.utc),
            run_name=run_name,
        )
    except Exception as exc:  # noqa: BLE001 - the link is optional
        print(f"WARNING: could not open the dashboard link: {exc}")
        return None
    if record is None:
        return None
    print_dashboard_link(record, output_mode=output_mode)
    return str(record["url"])


# ``release_meta`` key of the release's access policy; not written to run.json.
RELEASE_ACCESS_KEY = "agent_access"


def _release_access(release_meta: dict | None) -> AgentAccess | None:
    """The access policy a release run's trials pass to the engine's gateway."""
    raw = (release_meta or {}).get(RELEASE_ACCESS_KEY)
    return AgentAccess.model_validate(raw) if raw else None


def validate_inject_params(
    problem: str,
    scenario: str,
    topo_size: str,
    params: dict[str, Any],
    *,
    problems: list[str] | None = None,
    release: str | None = None,
) -> None:
    """Raise ValueError if inject params do not satisfy the problem schema."""
    resolved_problems = list(problems or row_problems({"problem": problem}))
    if is_healthy_case(problem):
        if params:
            raise ValueError(
                f"Healthy case {problem!r} does not accept inject parameters."
            )
        return
    if not params:
        raise ValueError(
            f"Missing inject parameters for {problem!r}. "
            f"Use --config with a YAML case or pass complete --set key=value flags. "
            f"Run `nika failure describe {problem}` for required fields."
        )

    kwargs: dict = {}
    if topo_size:
        kwargs["topo_size"] = topo_size
    if len(resolved_problems) > 1:
        nested = nested_inject_map(
            {"problem": problem, "problems": resolved_problems, "inject": params}
        )
        problem_inst = get_problem_instance(
            problem_names=resolved_problems,
            scenario_name=scenario,
            release=release,
            **kwargs,
        )
        if hasattr(problem_inst, "resolve_params"):
            problem_inst.resolve_params(nested)
        return

    problem_cls = get_problem_class(resolved_problems[0], scenario, release)
    if problem_cls is None:
        raise ValueError(f"Unknown problem {resolved_problems[0]!r}")
    params_class = getattr(problem_cls, "Params", None)
    if params_class is None:
        if params:
            raise ValueError(
                f"Problem {resolved_problems[0]!r} does not accept inject parameters."
            )
        return
    try:
        params_class(**params)
    except ValidationError as exc:
        raise ValueError(
            f"Invalid or incomplete inject parameters for {resolved_problems[0]!r}: {exc}. "
            f"Run `nika failure describe {resolved_problems[0]}` for required fields."
        ) from exc


def _ensure_messages_file(session_dir: Path) -> None:
    path = session_dir / MESSAGES_FILENAME
    if not path.exists():
        path.write_text("", encoding="utf-8")


def _require_submission(session_dir: Path) -> None:
    """Treat an agent return without a submission as an agent failure."""
    if not has_valid_submission(session_dir):
        raise RuntimeError(
            "Agent completed without writing required submission: "
            f"{session_dir / 'submission.json'}"
        )


def _ensure_placeholder_eval_metrics(
    session_dir: Path, *, score_status: str = "no_submission"
) -> None:
    metrics_path = session_dir / "eval_metrics.json"
    if metrics_path.exists():
        return
    scores = scores_for_status(score_status)  # type: ignore[arg-type]
    write_json_atomic(
        metrics_path,
        {
            **scores,
            "in_tokens": None,
            "out_tokens": None,
            "steps": None,
            "tool_calls": None,
            "tool_errors": None,
        },
    )


def _set_trial_outcome(
    session_dir: Path,
    *,
    outcome: str,
    status: str = "finished",
    agent_error: str | None = None,
    score_status: str | None = None,
) -> None:
    def _stamp(run_meta: dict[str, Any]) -> None:
        run_meta["outcome"] = outcome
        run_meta["status"] = status
        if agent_error is not None:
            run_meta["agent_error"] = agent_error
        if score_status is not None:
            run_meta["score_status"] = score_status
        # Watchdog kills never reach session.end_session(); stamp end_time here
        # so inspect Duration is not "—" for counted agent_failed / error slots.
        if not run_meta.get("end_time"):
            run_meta["end_time"] = datetime.now().isoformat()

    update_run_json(session_dir, _stamp)


def _trial_handle(session_id: str, session_dir: Path) -> TrialHandle:
    return TrialHandle(session_id=session_id, trial_dir=str(session_dir))


def _close_quietly(
    session_id: str,
    session_dir: Path,
    *,
    trace: LifecycleTrace,
    status: str = "finished",
) -> None:
    failure: Exception | None = None
    trace.start("teardown")
    try:
        # A killed worker's disposable engine is gone. Only the sandbox
        # lives on this host. Scoring reopens the run's recorded image.
        if not (
            firecracker_enabled()
            and active_trial_lab() is None
            and stop_recorded_trial(session_id, session_dir, status=status)
        ):
            stop_trial(
                benchmark_engine(),
                _trial_handle(session_id, session_dir),
                status=status,
            )
    except FileNotFoundError:
        pass  # Already closed (worker cleanup) or never registered.
    except Exception as cleanup_error:  # noqa: BLE001 - best effort
        failure = cleanup_error
        print(f"WARNING: could not clean up session {session_id}: {cleanup_error}")
    trace.end("teardown", failure)


def _score(
    session_id: str,
    session_dir: Path,
    *,
    result_dir: str | None,
    trace: LifecycleTrace,
    **kwargs: Any,
) -> None:
    """``score_trial`` for the trial, inside a ``grade`` stage."""
    with trace.stage("grade"):
        score_trial(
            benchmark_engine(),
            _trial_handle(session_id, session_dir),
            result_dir=result_dir,
            **kwargs,
        )


def _stamp_closed_outcome(
    *,
    session_id: str,
    session_dir: Path,
    result_dir: str | None,
    outcome: str,
    status: str,
    agent_error: str | None,
) -> None:
    """Record the outcome through the closed session (updates the index too)."""
    try:
        session = Session().load_closed_session(
            session_id=session_id, result_dir=result_dir, session_dir=session_dir
        )
        session.update_run_meta("outcome", outcome)
        if agent_error is not None:
            session.update_run_meta("agent_error", agent_error)
        session.update_run_meta("status", status)
    except Exception:  # noqa: BLE001 - fall back to direct file write
        _set_trial_outcome(
            session_dir, outcome=outcome, status=status, agent_error=agent_error
        )


def _finalize_failed_trial(
    *,
    session_id: str,
    session_dir: Path,
    result_dir: str | None,
    error: BaseException,
    outcome: str,
    trace: LifecycleTrace,
) -> None:
    """Close the lab and stamp a post-inject failure outcome with ``score_status``.

    Callers finalize only trials that became ready (``begin`` returned), so
    the agent had a valid task. ``agent_failed`` is a counted finished slot
    (kept by resume).
    ``endpoint_failed`` / ``infra_failed`` are retryable: ``status=error``, not
    counted, cleaned on resume — no eval_metrics placeholders for those.
    """
    status = "finished" if outcome == "agent_failed" else "error"
    _close_quietly(session_id, session_dir, status=status, trace=trace)
    _ensure_messages_file(session_dir)

    has_submission = has_valid_submission(session_dir)
    if has_submission:
        # Submission-first: agent finished even if a later step failed.
        outcome = "success"
        status = "finished"
        score_status = "scored"
    elif outcome == "infra_failed":
        score_status = "infra_error"
    elif outcome == "endpoint_failed":
        score_status = resolve_score_status(has_submission=False, infra_evidence=False)
    else:
        score_status = resolve_score_status(
            has_submission=False, infra_evidence=is_infra_error_evidence(error)
        )

    _set_trial_outcome(
        session_dir,
        outcome=outcome,
        status=status,
        agent_error=str(error),
        score_status=score_status,
    )

    # Counted finished slots get metrics; retryable error slots do not.
    if status == "finished":
        try:
            _score(
                session_id,
                session_dir,
                result_dir=result_dir,
                trace=trace,
                infra_evidence=score_status == "infra_error",
            )
        except Exception as eval_error:  # noqa: BLE001 - still record failure
            print(
                f"WARNING: could not write eval metrics for "
                f"trial {session_id}: {eval_error}"
            )
            if has_valid_submission(session_dir):
                score_status = "grading_error"
                outcome = "success"
            _ensure_placeholder_eval_metrics(session_dir, score_status=score_status)
            _set_trial_outcome(
                session_dir,
                outcome=outcome,
                status=status,
                agent_error=str(error),
                score_status=score_status,
            )

    _stamp_closed_outcome(
        session_id=session_id,
        session_dir=session_dir,
        result_dir=result_dir,
        outcome=outcome,
        status=status,
        agent_error=str(error),
    )
    try:
        session = Session().load_closed_session(
            session_id=session_id, result_dir=result_dir, session_dir=session_dir
        )
        session.update_run_meta("score_status", score_status)
    except Exception:  # noqa: BLE001 - best effort
        pass


def _finalize_post_inject_failure(
    *,
    session_id: str,
    session_dir: Path,
    result_dir: str | None,
    error: BaseException,
    trace: LifecycleTrace,
) -> str:
    """Finalize a trial that failed after it became ready for the agent.

    A valid ``submission.json`` means the agent finished its task, so the trial
    is a ``success`` even when a later step (agent timeout, sandbox teardown,
    worker kill) failed. Otherwise classify the failure. Returns the outcome.
    """
    if has_valid_submission(session_dir):
        _close_and_eval_success(
            session_id=session_id,
            session_dir=session_dir,
            result_dir=result_dir,
            agent_error=str(error),
            trace=trace,
        )
        return "success"
    outcome = classify_trial_failure(error, session_dir=session_dir)
    _finalize_failed_trial(
        session_id=session_id,
        session_dir=session_dir,
        result_dir=result_dir,
        error=error,
        outcome=outcome,
        trace=trace,
    )
    return outcome


def _finalize_timed_out_trial(
    trial: Trial,
    *,
    result_dir: str | None,
    error: BaseException,
    trace: LifecycleTrace | None = None,
) -> None:
    """Finalize a stopped worker's trial if task setup completed."""
    if trace is None:
        trace = _trial_trace(trial, result_dir=result_dir, release_meta=None)
    results_root = resolve_results_root(result_dir)
    session_dir = trial_dir(results_root, trial.case_key, trial.trial_index)
    session_id = (
        store_session_id_for_trial(trial.trial_id, result_dir) or trial.trial_id
    )
    if not trial_ready(session_dir):
        # Killed before ``begin`` returned: nothing to score, but undeploy the
        # lab so it cannot overlap the next (possibly exclusive) trial.
        _close_quietly(session_id, session_dir, status="error", trace=trace)
        return
    outcome = _finalize_post_inject_failure(
        session_id=session_id,
        session_dir=session_dir,
        result_dir=result_dir,
        error=error,
        trace=trace,
    )
    print(f"[{trial.trial_id}] finalized killed trial as {outcome} under {session_dir}")


def _close_and_eval_success(
    *,
    session_id: str,
    session_dir: Path,
    result_dir: str | None,
    trace: LifecycleTrace,
    agent_error: str | None = None,
    closed: bool = False,
) -> None:
    """Close, stamp ``outcome=success`` ASAP, then write eval metrics.

    ``agent_error`` records a failure that happened after the submission.
    ``closed`` means the caller already stopped the trial.
    """
    if not closed:
        # A teardown hiccup must not turn a valid submission into agent_failed.
        _close_quietly(session_id, session_dir, trace=trace)
    _ensure_messages_file(session_dir)
    _set_trial_outcome(
        session_dir, outcome="success", agent_error=agent_error, score_status="scored"
    )
    try:
        _score(session_id, session_dir, result_dir=result_dir, trace=trace)
    except Exception as eval_error:  # noqa: BLE001 - outcome already stamped
        # Never write -1 placeholders for a success: --resume scores it again.
        print(
            f"WARNING: could not write eval metrics for success "
            f"trial {session_id}: {eval_error}"
        )
    _stamp_closed_outcome(
        session_id=session_id,
        session_dir=session_dir,
        result_dir=result_dir,
        outcome="success",
        status="finished",
        agent_error=agent_error,
    )


def run_single_case(
    problem: str,
    scenario: str,
    topo_size: str,
    agent_type: str,
    llm_provider: str | None,
    model: str | None,
    max_steps: int | None,
    *,
    inject_params: dict[str, Any],
    problems: list[str] | None = None,
    result_dir: str | None = None,
    session_tag: str | None = None,
    release_meta: dict | None = None,
    trial_id: str | None = None,
    trial_index: int | None = None,
    case_key: str | None = None,
    expected_root_causes: list | None = None,
    candidate_option_id: str | None = None,
    topo: str | None = None,
    igp: str | None = None,
    bgp_mode: str | None = None,
    rpki: bool | None = None,
    backend: str | None = None,
    device_profile: str | None = None,
    telemetry: list[str] | None = None,
    traffic: dict[str, Any] | None = None,
    schedule: dict[str, Any] | None = None,
    verbose: bool = False,
    progress: BenchmarkProgress | None = None,
    progress_label: str | None = None,
    trace: LifecycleTrace | None = None,
) -> tuple[str, Path]:
    """Run one benchmark case (env → inject → agent → close + metrics).

    LLM judge and CSV summary are offline via ``nika eval judge`` /
    ``nika eval summary``.

    Returns:
        The session id and session directory for the completed run.
    """

    row = benchmark_row_from_case(
        scenario=scenario,
        problem=problem,
        topo_size=topo_size,
        inject_params=inject_params,
        topo=topo,
        igp=igp,
        bgp_mode=bgp_mode,
        rpki=rpki,
        backend=backend,
        device_profile=device_profile,
        telemetry=telemetry,
        traffic=traffic,
        problems=problems,
        schedule=schedule,
        release=(release_meta or {}).get("version"),
    )
    deploy_bits = [
        f"{_ISP_BANNER_LABELS[key]}: {'on' if key == 'rpki' else row[key]}"
        for key in ISP_DEPLOY_KEYS
        if row.get(key)
    ]
    if telemetry:
        deploy_bits.append(f"Telemetry: {', '.join(telemetry)}")
    if row.get("traffic"):
        deploy_bits.append(f"Traffic: {row['traffic']['pattern']}")
    # Batch trials stay quiet unless -v; bare single-case CLI keeps the banner.
    if verbose or not trial_id:
        print(
            f"Running benchmark for Problem: {problem}, Scenario: {scenario}, "
            f"Topo Size: {topo_size}"
            + (f", {', '.join(deploy_bits)}" if deploy_bits else "")
            + (f", Trial: {trial_id}" if trial_id else ""),
            flush=True,
        )

    if not verbose:
        quiet_third_party_logging()

    scenario_topo_size = (
        resolve_scenario_topo_size(scenario, topo_size)
        if scenario_requires_topo_size(scenario)
        else None
    )
    return _run_engine_trial(
        {
            "task": row,
            "failures": row_problems(row),
            "inject": dict(row.get("inject") or {}),
            "expected_root_causes": expected_root_causes,
            "healthy": is_healthy_case(problem),
            "release": (release_meta or {}).get("version"),
        },
        facts={
            "scenario_name": resolve_scenario_id(scenario),
            "scenario_topo_size": scenario_topo_size,
            "problem_names": row_problems(row),
        },
        scheduled=row.get("schedule") is not None,
        summary=f"scenario={scenario} problem={problem}",
        agent_type=agent_type,
        llm_provider=llm_provider,
        model=model,
        max_steps=max_steps,
        result_dir=result_dir,
        session_tag=session_tag,
        release_meta=release_meta,
        trial_id=trial_id,
        trial_index=trial_index,
        case_key=case_key,
        candidate_option_id=candidate_option_id,
        verbose=verbose,
        progress=progress,
        progress_label=progress_label,
        trace=trace,
    )


def _run_engine_trial(
    task_fields: dict[str, Any],
    *,
    facts: dict[str, Any],
    scheduled: bool,
    summary: str,
    agent_type: str,
    llm_provider: str | None,
    model: str | None,
    max_steps: int | None,
    result_dir: str | None,
    session_tag: str | None,
    release_meta: dict | None,
    trial_id: str | None,
    trial_index: int | None,
    case_key: str | None,
    candidate_option_id: str | None = None,
    verbose: bool = False,
    progress: BenchmarkProgress | None = None,
    progress_label: str | None = None,
    trace: LifecycleTrace | None = None,
) -> tuple[str, Path]:
    """Run one trial on the benchmark engine (env → inject → agent → score).

    *task_fields* name the task in the ``TrialRequest``; *facts* are the
    task's scenario, size, and faults as the frontend knows them. *scheduled*
    tells that the task row has a schedule, which the engine must support.
    *trace* records the lifecycle stages; a batch trial passes the one whose
    ``setup`` stage it already opened. The frontend alone writes the trial's
    ``run.json``.
    """

    def _phase(name: str) -> None:
        if progress is not None and progress_label:
            progress.set_phase(progress_label, name)

    predetermined_dir: str | None = None
    if trial_id:
        results_root = resolve_results_root(result_dir)
        resolved_case_key = case_key
        resolved_trial_index = trial_index
        if resolved_case_key is None or resolved_trial_index is None:
            if "__t" not in trial_id:
                raise ValueError(
                    f"Invalid trial_id {trial_id!r}; expected '{{case_key}}__tNN'."
                )
            key_part, index_part = trial_id.rsplit("__t", 1)
            resolved_case_key = resolved_case_key or key_part
            resolved_trial_index = resolved_trial_index or int(index_part)
        predetermined_dir = str(
            trial_dir(results_root, resolved_case_key, int(resolved_trial_index))
        )
        case_key = resolved_case_key
        trial_index = int(resolved_trial_index)

    if progress is not None and progress_label and predetermined_dir:
        progress.attach_session(progress_label, predetermined_dir)

    engine = benchmark_engine()
    request = TrialRequest(
        **task_fields,
        # Trial directory stays ``trials/{trial_id}``; SessionStore key must also
        # incorporate result_dir so parallel same-task runs do not share a lab.
        session_id=store_session_id_for_trial(trial_id, result_dir) or trial_id,
        trial_dir=predetermined_dir,
        result_dir=result_dir,
        session_tag=session_tag,
    )

    if trace is None:
        trace = LifecycleTrace(
            trial_id=trial_id,
            run_id=run_id_of(release_meta),
            setup_mode="fresh",
            session_dir=predetermined_dir,
        )
    _phase("deploy")
    trace.start("setup")
    try:
        handle = engine.start_trial(request)
    except BaseException as error:
        trace.end("setup", error)
        if (
            isinstance(error, Exception)
            and predetermined_dir is not None
            and request.session_id
        ):
            record_failed_start(
                TrialHandle(session_id=request.session_id, trial_dir=predetermined_dir),
                facts,
            )
        raise
    trace.attach(handle.trial_path)
    trace.end("setup")
    session_id = handle.session_id
    session_dir = handle.trial_path
    ready = False
    scheduler = None
    try:
        record = TrialRecord.create(
            handle,
            engine=engine_record(engine, handle, request.release),
            facts=facts,
        )
        _phase("prepare")
        with trace.stage("prepare"):
            task = engine.begin(handle)
            if scheduled and not task.scheduled:
                raise EngineError(
                    "This benchmark engine does not support scheduled tasks"
                )
            if task.scheduled:
                from nika.benchmark_engine.schedule import EngineSessionScheduler

                scheduler = EngineSessionScheduler(engine, handle)
                scheduler.prepare()
        record.update_session("task_description", task.task_description)
        # Failed-trial triage reads this: the agent got a valid task.
        record.update_session("ready", True)
        ready = True

        if release_meta:
            for key, value in release_fields_for_session(release_meta).items():
                record.update_session(key, value)
        if candidate_option_id:
            record.update_session("candidate_option_id", candidate_option_id)
        if trial_id:
            record.update_session("trial_id", trial_id)
            if trial_index is not None:
                record.update_session("trial_index", trial_index)
            if case_key is not None:
                record.update_session("case_key", case_key)

        _phase("agent")

        def release_scheduled_agent():
            scheduler.start()
            scheduler.wait_agent_start()

        trace.start("agent")
        try:
            start_agent(
                agent_type=agent_type,
                llm_provider=llm_provider,
                model=model,
                max_steps=max_steps,
                session_id=session_id,
                task_description=task.task_description,
                trial_record=record,
                # Bare single-case CLI streams agent output like session-mode
                # ``nika agent run``; batch trials stay quiet.
                stream_output=not trial_id,
                # Engines from before presence_checks need the frontend's reads.
                check_fault_presence=not engine_checks_fault_presence(
                    engine, request.release
                ),
                access=_release_access(release_meta),
                diagnosis_ready=release_scheduled_agent
                if scheduler is not None
                else None,
            )
            if scheduler is not None:
                scheduler.raise_if_failed()
        except BaseException as error:
            trace.end("agent", error)
            raise
        finally:
            if scheduler is not None:
                owned_scheduler, scheduler = scheduler, None
                owned_scheduler.close()
        trace.end("agent")
        _require_submission(session_dir)

        _phase("eval")
        if trial_id:
            # Batch trials: close then stamp outcome before metrics so a kill
            # mid-eval still leaves a counted success for --resume. Stopping
            # recovers the timeline; a recovery error fails the trial below.
            with trace.stage("teardown"):
                stop_trial(engine, handle)
            _close_and_eval_success(
                session_id=session_id,
                session_dir=session_dir,
                result_dir=result_dir,
                trace=trace,
                closed=True,
            )
        else:
            with trace.stage("teardown"):
                try:
                    stop_trial(engine, handle)
                except FileNotFoundError:
                    pass  # Closed by another process while the agent ran.
            with trace.stage("grade"):
                score_trial(engine, handle, result_dir=result_dir)
            _ensure_messages_file(session_dir)
            try:
                closed = Session().load_closed_session(
                    session_id=session_id,
                    result_dir=result_dir,
                    session_dir=session_dir,
                )
                closed.update_run_meta("outcome", "success")
            except Exception:  # noqa: BLE001 - still mark outcome on disk
                _set_trial_outcome(
                    session_dir, outcome="success", score_status="scored"
                )
    except BaseException as exc:
        if scheduler is not None:
            try:
                scheduler.close()
            except Exception as cleanup_error:
                exc.add_note(f"Schedule cleanup failed: {cleanup_error}")
        # Ctrl+C / SystemExit: undeploy the lab, leave the trial incomplete for
        # --resume, and re-raise. Do not count as agent_failed.
        trace.end_all(exc)
        if _is_user_interrupt(exc):
            try:
                with trace.stage("teardown"):
                    stop_trial(engine, handle, status="aborted")
                _mark_session_aborted(session_dir)
                print(f"cleaned up interrupted session {session_id} (lab undeployed)")
            except Exception as cleanup_error:  # noqa: BLE001 - best effort
                print(
                    f"WARNING: could not clean up interrupted session "
                    f"{session_id}: {cleanup_error}"
                )
            raise

        # Batch runs (--config / --release): post-inject failures become
        # success (valid submission), counted agent_failed, or retryable
        # endpoint_failed / infra_failed. Bare single-case CLI (no trial_id)
        # still raises so abort-on-error behavior is preserved.
        if trial_id and ready:
            outcome = _finalize_post_inject_failure(
                session_id=session_id,
                session_dir=session_dir,
                result_dir=result_dir,
                error=exc,
                trace=trace,
            )
            vprint(
                verbose or not trial_id,
                f"{_BENCHMARK_DONE_PREFIX}session_id={session_id} {summary} "
                f"session_dir={session_dir} outcome={outcome}",
            )
            if outcome in RETRYABLE_OUTCOMES:
                # Surface as a continuing failure so retry-passes / resume see it.
                raise
            return session_id, session_dir

        _close_quietly(session_id, session_dir, status="error", trace=trace)
        vprint(verbose, f"cleaned up failed session {session_id} (lab undeployed)")

        def _mark_error(run_meta: dict[str, Any]) -> None:
            run_meta["status"] = "error"
            if not run_meta.get("outcome"):
                run_meta["outcome"] = "error"

        try:
            update_run_json(session_dir, _mark_error)
        except OSError:
            pass
        raise

    vprint(
        verbose or not trial_id,
        f"{_BENCHMARK_DONE_PREFIX}session_id={session_id} {summary} "
        f"session_dir={session_dir}",
    )
    return session_id, session_dir


def run_benchmark_from_yaml(
    benchmark_file: str,
    agent_type: str,
    llm_provider: str | None,
    model: str | None,
    max_steps: int | None,
    *,
    batch_size: int = 1,
    heavy_batch_size: int = 1,
    result_dir: str | None = None,
    resume: bool = True,
    session_tag: str | None = None,
    case_timeout: int = 0,
    continue_on_error: bool = False,
    retry_passes: int = 0,
    release_meta: dict | None = None,
    task_ids: list[str] | None = None,
    yes: bool = False,
    verbose: bool = False,
    output_mode: OutputMode = "human",
    plan_header: str | None = None,
    skip_licensed: bool = False,
    device_profiles: list[str] | None = None,
) -> None:
    """Run ad-hoc YAML cases via the shared trial runner (``n_trials=1``).

    Results land under ``{result_dir}/trials/{case_key}__t01/``, matching release
    trials/ layout. Resume / batch / timeout / retry use the same orchestrator.
    """
    run_benchmark_trials(
        benchmark_file=benchmark_file,
        agent_type=agent_type,
        llm_provider=llm_provider,
        model=model,
        max_steps=max_steps,
        n_trials=1,
        batch_size=batch_size,
        heavy_batch_size=heavy_batch_size,
        result_dir=result_dir,
        resume=resume,
        session_tag=session_tag,
        case_timeout=case_timeout,
        continue_on_error=continue_on_error,
        retry_passes=retry_passes,
        release_meta=release_meta,
        task_ids=task_ids,
        yes=yes,
        verbose=verbose,
        output_mode=output_mode,
        plan_header=plan_header,
        skip_licensed=skip_licensed,
        device_profiles=device_profiles,
    )


def _run_trial(
    trial: Trial,
    *,
    agent_type: str,
    llm_provider: str | None,
    model: str | None,
    max_steps: int | None,
    result_dir: str | None,
    session_tag: str | None,
    release_meta: dict | None,
    verbose: bool = False,
    progress: BenchmarkProgress | None = None,
) -> None:
    # Runs in-process or as a spawn worker; silence before FastMCP re-import noise.
    quiet_third_party_logging()
    trace = _trial_trace(trial, result_dir=result_dir, release_meta=release_meta)
    # Restoring a lab image (Firecracker) is part of the trial's setup.
    trace.start("setup")
    try:
        with _firecracker_trial_scope(
            trial, agent_type=agent_type, result_dir=result_dir
        ):
            _run_trial_case(
                trial,
                agent_type=agent_type,
                llm_provider=llm_provider,
                model=model,
                max_steps=max_steps,
                result_dir=result_dir,
                session_tag=session_tag,
                release_meta=release_meta,
                verbose=verbose,
                progress=progress,
                trace=trace,
            )
    except BaseException as error:
        trace.end_all(error)
        raise


def _trial_trace(
    trial: Trial, *, result_dir: str | None, release_meta: dict | None
) -> LifecycleTrace:
    """Lifecycle trace written to the batch trial's directory."""
    return LifecycleTrace(
        trial_id=trial.trial_id,
        run_id=run_id_of(release_meta),
        setup_mode="restore" if firecracker_enabled() else "fresh",
        session_dir=trial_dir(
            resolve_results_root(result_dir), trial.case_key, trial.trial_index
        ),
    )


def _firecracker_trial_scope(trial: Trial, *, agent_type: str, result_dir: str | None):
    """Restore the trial's lab from a lab image with Firecracker execution."""
    if not firecracker_enabled():
        return nullcontext()
    from nika.agents.registry import get_agent_spec
    from nika.agents.sandbox.config import resolve_sandbox_config

    return TrialLab(
        trial_variant(trial),
        trial_key=store_session_id_for_trial(trial.trial_id, result_dir)
        or trial.trial_id,
        owner=str(resolve_results_root(result_dir)),
        sandbox_backend=(
            resolve_sandbox_config().backend
            if get_agent_spec(agent_type).template is not None
            else None
        ),
        case_row=trial.row
        if trial.row is not None and wants_case_image(trial.row)
        else None,
    )


def _run_trial_case(
    trial: Trial,
    *,
    agent_type: str,
    llm_provider: str | None,
    model: str | None,
    max_steps: int | None,
    result_dir: str | None,
    session_tag: str | None,
    release_meta: dict | None,
    verbose: bool = False,
    progress: BenchmarkProgress | None = None,
    trace: LifecycleTrace | None = None,
) -> None:
    task = trial.task
    if task is not None:
        # A release task: its benchmark engine reads the task by its ID.
        meta = release_meta or {}
        if verbose:
            print(
                f"Running benchmark for Problem: {'+'.join(task.faults)}, "
                f"Scenario: {task.scenario}, Topo Size: {task.topo_size or ''}, "
                f"Trial: {trial.trial_id}",
                flush=True,
            )
        _run_engine_trial(
            {
                "task_id": task.task_id,
                "release": str(meta["version"]),
                "split": str(meta["split"]),
            },
            facts={
                "scenario_name": task.scenario,
                "scenario_topo_size": task.topo_size,
                "problem_names": list(task.faults),
            },
            scheduled=False,
            summary=f"scenario={task.scenario} problem={'+'.join(task.faults)}",
            agent_type=agent_type,
            llm_provider=llm_provider,
            model=model,
            max_steps=max_steps,
            result_dir=result_dir,
            session_tag=session_tag,
            release_meta=release_meta,
            trial_id=trial.trial_id,
            trial_index=trial.trial_index,
            case_key=trial.case_key,
            verbose=verbose,
            progress=progress,
            progress_label=trial.label if progress is not None else None,
            trace=trace,
        )
        return
    row = trial.row
    assert row is not None
    problems = row_problems(row)
    expected_root_causes = (
        None
        if row.get("root_causes_status") == "unresolved"
        else row.get("root_causes")
    )
    run_single_case(
        problem=row["problem"],
        problems=problems,
        scenario=row["scenario"],
        topo_size=row.get("topo_size") or "",
        inject_params=row["inject"],
        expected_root_causes=expected_root_causes,
        candidate_option_id=row.get("candidate_option_id"),
        release_meta=release_meta,
        agent_type=agent_type,
        llm_provider=llm_provider,
        model=model,
        max_steps=max_steps,
        result_dir=result_dir,
        session_tag=session_tag,
        trial_id=trial.trial_id,
        trial_index=trial.trial_index,
        case_key=trial.case_key,
        **{key: row.get(key) for key in ISP_DEPLOY_KEYS},
        telemetry=row.get("telemetry"),
        traffic=row.get("traffic"),
        **({"schedule": row["schedule"]} if row.get("schedule") is not None else {}),
        verbose=verbose,
        progress=progress,
        progress_label=trial.label if progress is not None else None,
        trace=trace,
    )


def _record_worker_crash(
    results_root: Path,
    session_dir: Path,
    *,
    exit_code: int | None,
    last_error: str | None,
) -> None:
    signal_number = None
    if exit_code is not None and is_signal_exit_code(exit_code):
        signal_number = -exit_code if exit_code < 0 else exit_code - 128
    crash = {"exit_code": exit_code, "signal": signal_number, "last_error": last_error}
    # Resume clears the trial directory. Keep the latest crash at the run root.
    report_path = results_root / "worker-crashes" / f"{session_dir.name}.json"
    try:
        write_json_atomic(report_path, crash)
    except OSError as error:
        print(f"WARNING: could not write worker crash report {report_path}: {error}")
    try:
        update_run_json(session_dir, lambda meta: meta.update(worker_crash=crash))
    except OSError as error:
        print(f"WARNING: could not record worker crash in {session_dir}: {error}")


def _run_trial_with_timeout(
    trial: Trial,
    *,
    case_timeout: int,
    agent_type: str,
    llm_provider: str | None,
    model: str | None,
    max_steps: int | None,
    result_dir: str | None,
    session_tag: str | None,
    release_meta: dict | None,
    isolate: bool = False,
    verbose: bool = False,
    progress: BenchmarkProgress | None = None,
) -> None:
    """Run one trial; spawn a process when ``case_timeout`` > 0 or ``isolate``."""
    kwargs = dict(
        agent_type=agent_type,
        llm_provider=llm_provider,
        model=model,
        max_steps=max_steps,
        result_dir=result_dir,
        session_tag=session_tag,
        release_meta=release_meta,
        verbose=verbose,
    )
    # A schedule's timeline runs in a worker process; a release task may have
    # one, which only its engine knows.
    may_schedule = trial.row is None or trial.row.get("schedule") is not None
    if case_timeout <= 0 and not isolate and not may_schedule:
        # In-process: Live can receive phase hooks directly.
        _run_trial(trial, progress=progress, **kwargs)
        return

    import multiprocessing

    from nika.workflows.benchmark._trial_worker import run_trial_worker

    current_releases_dir = releases_dir()
    if current_releases_dir != BENCHMARK_DIR / "releases":
        kwargs["releases_root"] = str(current_releases_dir)

    apply_worker_warning_env()
    ctx = multiprocessing.get_context("spawn")
    # Spawn worker must not receive the Live progress object.
    proc = ctx.Process(target=run_trial_worker, kwargs={"trial": trial, **kwargs})
    proc.start()
    _register_trial_proc(proc)
    join_timeout = case_timeout if case_timeout > 0 else None
    try:
        try:
            proc.join(join_timeout)
        except KeyboardInterrupt:
            # The worker got SIGINT too; give it the same grace to undeploy.
            _terminate_active_trial_workers()
            raise
        # Parent is stopping workers (Ctrl+C / --abort-on-error); do not stamp
        # an outcome — leave the trial incomplete for --resume.
        if _interrupt_cleanup_active:
            _stop_worker(proc)
            raise KeyboardInterrupt()
        timed_out = proc.is_alive()
        results_root = resolve_results_root(result_dir)
        session_dir = trial_dir(results_root, trial.case_key, trial.trial_index)
        if timed_out:
            if case_timeout > 0:
                # Before SIGTERM, so the worker sees its running stage ended.
                close_open_stages(
                    session_dir,
                    "timeout",
                    error=f"case exceeded --case-timeout ({case_timeout}s)",
                )
            # SIGTERM runs the worker's cleanup (sandbox, gateway, lab).
            _stop_worker(proc)
            if case_timeout <= 0:
                raise RuntimeError(f"[{trial.trial_id}] trial worker did not exit")
        exit_code = proc.exitcode
        if not timed_out and exit_code in (0, None):
            return
        # Stages a killed or crashed worker left open.
        close_open_stages(
            session_dir,
            "aborted" if timed_out else "error",
            error=f"trial worker exited with code {exit_code}",
        )
        logged = last_session_error(session_dir)
        if timed_out:
            leak_hint = (
                "Its VM copy is released when the worker exits."
                if firecracker_enabled()
                else "Its lab may be leaked — check `nika session ps`."
            )
            error = RuntimeError(
                f"[{trial.trial_id}] case exceeded --case-timeout ({case_timeout}s) "
                f"and was killed. {leak_hint}"
            )
        else:
            error = RuntimeError(
                f"[{trial.trial_id}] trial worker exited with code {exit_code}"
                + (f": {logged}" if logged else "")
            )
        try:
            if (
                timed_out
                or not trial_ready(session_dir)
                or (
                    not is_valid_trial(session_dir)
                    and not is_finalized_failure(session_dir)
                    and not (
                        has_valid_submission(session_dir)
                        and heal_trial_outcome(session_dir)
                    )
                )
            ):
                _finalize_timed_out_trial(
                    trial,
                    result_dir=result_dir,
                    error=error,
                    trace=_trial_trace(
                        trial, result_dir=result_dir, release_meta=release_meta
                    ),
                )
        finally:
            _record_worker_crash(
                results_root,
                session_dir,
                exit_code=exit_code,
                last_error=logged,
            )
        raise error
    finally:
        _unregister_trial_proc(proc)
        if firecracker_enabled():
            # A killed worker cannot delete its VM copy; release it here.
            release_trial(
                store_session_id_for_trial(trial.trial_id, result_dir) or trial.trial_id
            )


def _run_trials_batch(
    trials_batch: list[Trial],
    *,
    continue_on_error: bool,
    case_timeout: int,
    agent_type: str,
    llm_provider: str | None,
    model: str | None,
    max_steps: int | None,
    result_dir: str | None,
    session_tag: str | None,
    release_meta: dict | None,
    max_workers: int | None = None,
    heavy_batch_size: int = 1,
    verbose: bool = False,
    progress: BenchmarkProgress | None = None,
    on_trial_finished: Any | None = None,
    endpoint_guard: Any | None = None,
) -> list[str]:
    """Run trials with a concurrency cap (sliding window).

    ``max_workers`` limits how many light trials run at once and
    ``heavy_batch_size`` how many heavy trials (Containerlab, k8s/llmd/XRd,
    topo_size ``l``) run at once. When one finishes, the next pending trial
    starts immediately — slots are not held empty until a fixed wave drains.
    Light and heavy trials never run at the same time; with the default
    ``heavy_batch_size=1`` each heavy trial has the host to itself. Parallel
    work uses spawn processes for isolation. Each light phase may backfill
    at most one light batch past waiting heavy trials before
    draining for the heavy tier.
    """
    failures: list[str] = []
    if not trials_batch:
        return failures
    if firecracker_enabled():
        trials_batch = group_by_variant(trials_batch)
    limits = tier_limits(
        batch_size=max_workers or len(trials_batch),
        heavy_batch_size=heavy_batch_size,
    )
    workers = max(1, min(max(limits.values()), len(trials_batch)))
    # Parallel Kathara/MCP work is not safe on shared in-process clients.
    isolate = workers > 1
    shared = dict(
        case_timeout=case_timeout,
        agent_type=agent_type,
        llm_provider=llm_provider,
        model=model,
        max_steps=max_steps,
        result_dir=result_dir,
        session_tag=session_tag,
        release_meta=release_meta,
        isolate=isolate,
        verbose=verbose,
    )
    from nika.run_config.loader import get_run_config
    from nika.workflows.benchmark.endpoint import EndpointBackoff, probe_model

    guard = endpoint_guard or EndpointBackoff(
        get_run_config().benchmark,
        lambda timeout: probe_model(
            llm_provider, model, timeout, agent_type=agent_type
        ),
    )
    results_root = resolve_results_root(result_dir)

    def _begin_progress(trial: Trial) -> None:
        if progress is not None:
            progress.start_trials([trial.label])
            progress.attach_session(
                trial.label,
                trial_dir(results_root, trial.case_key, trial.trial_index),
            )
            # Spawn workers cannot push phases; start at deploy then agent.
            progress.set_phase(trial.label, "deploy")
            if case_timeout > 0 or isolate:
                progress.set_phase(trial.label, "agent")
        elif verbose:
            if workers == 1 and case_timeout <= 0:
                print(f"{trial.label} {trial.trial_id} running")
            else:
                print(f"[batch] start {trial.label} {trial.trial_id}")

    def _on_finished(trial: Trial, *, failed: bool = False) -> None:
        if progress is None:
            return
        session_dir = trial_dir(results_root, trial.case_key, trial.trial_index)
        # Only advance the Live counter for counted slots. Incomplete failures
        # stay retryable and must not inflate completed / success stats.
        if is_valid_trial(session_dir) or heal_trial_outcome(session_dir):
            counted_fail = failed or trial_outcome(session_dir) == "agent_failed"
            progress.finish_trial(
                trial.label,
                metrics=read_trial_metrics(session_dir),
                failed=counted_fail,
            )
        else:
            progress.abandon_trial(trial.label)

    def _report_failure(trial: Trial, error: Exception) -> None:
        msg = f"TRIAL FAILED (continuing): [{trial.trial_id}] {error}"
        if progress is not None:
            progress.log(msg)
        else:
            print(msg)
        failures.append(f"[{trial.trial_id}] {error}")

    def _notify_finished(trial: Trial) -> None:
        guard.record(
            trial_outcome(trial_dir(results_root, trial.case_key, trial.trial_index))
        )
        if on_trial_finished is not None:
            on_trial_finished(trial)

    def _run_one(trial: Trial) -> None:
        _begin_progress(trial)
        try:
            _run_trial_with_timeout(trial, progress=progress, **shared)
        except KeyboardInterrupt:
            # Interrupted trials stay incomplete and are rerun on resume.
            raise
        except BaseException:
            seal_traces(trial_dir(results_root, trial.case_key, trial.trial_index))
            raise
        seal_traces(trial_dir(results_root, trial.case_key, trial.trial_index))

    def _abort_in_flight() -> None:
        # --abort-on-error: stop peers through the SIGTERM grace path so they
        # undeploy their labs, then sweep sessions still running under this run.
        cleanup_benchmark_interrupt(result_dir, signal_workers=True)

    # Ctrl+C: re-raise; ``run_benchmark_trials`` runs cleanup exactly once.
    if workers == 1:
        for trial in trials_batch:
            guard.wait()
            try:
                _run_one(trial)
            except Exception as e:  # noqa: BLE001
                _on_finished(trial, failed=True)
                _notify_finished(trial)
                if not continue_on_error:
                    raise
                _report_failure(trial, e)
            else:
                _on_finished(trial)
                _notify_finished(trial)
        return failures

    if verbose and progress is None:
        print(
            f"[batch] running {len(trials_batch)} trial(s) "
            f"(max {limits['light']} light / {limits['heavy']} heavy concurrent)"
        )

    # Avoid ``with ThreadPoolExecutor``: on Ctrl+C its __exit__ joins worker
    # threads that are blocked in Process.join, hanging forever. Shut down
    # without waiting after terminating child processes.
    pool = ThreadPoolExecutor(max_workers=workers)
    pending = list(trials_batch)
    # future -> (trial, resource_class)
    futures: dict[Any, tuple[Trial, str]] = {}
    in_flight: dict[str, int] = {}
    # Firecracker execution with huge pages: expected huge-page use of running copies.
    hugepage_pool = hugepage_pool_mib() if firecracker_enabled() else None
    hugepages_in_flight: dict[Any, int] = {}
    # Each light phase may bypass waiting heavy trials at most one batch.
    # Once spent, drain the light tier so heavy trials cannot be starved.
    backfill_remaining = limits["light"]

    def _admit_available() -> None:
        nonlocal backfill_remaining
        if pending and guard.paused:
            if futures:
                return
            guard.wait()
        if not futures:
            backfill_remaining = limits["light"]
        while len(futures) < workers and pending:
            index = pick_admissible(
                pending,
                in_flight=in_flight,
                limits=limits,
                allow_light_backfill=backfill_remaining > 0,
            )
            if index is None:
                break
            need = (
                hugepage_need_mib(trial_variant(pending[index]))
                if hugepage_pool is not None
                else 0
            )
            if (
                futures
                and hugepage_pool is not None
                and sum(hugepages_in_flight.values()) + need > hugepage_pool
            ):
                break  # wait until running copies free huge pages
            cls = resource_class(pending[index])
            if cls == CLASS_LIGHT and any(
                resource_class(trial) != CLASS_LIGHT for trial in pending[:index]
            ):
                backfill_remaining -= 1
            trial = pending.pop(index)
            in_flight[cls] = in_flight.get(cls, 0) + 1
            future = pool.submit(_run_one, trial)
            futures[future] = (trial, cls)
            hugepages_in_flight[future] = need

    try:
        _admit_available()
        while futures:
            finished, _ = wait_futures(
                futures, timeout=0.2, return_when=FIRST_COMPLETED
            )
            for future in finished:
                trial, cls = futures.pop(future)
                in_flight[cls] = max(0, in_flight.get(cls, 0) - 1)
                hugepages_in_flight.pop(future, None)
                try:
                    future.result()
                except Exception as e:  # noqa: BLE001
                    _on_finished(trial, failed=True)
                    _notify_finished(trial)
                    if not continue_on_error:
                        _abort_in_flight()
                        raise
                    _report_failure(trial, e)
                else:
                    _on_finished(trial)
                    _notify_finished(trial)
            if futures or pending:
                guard.poll()
            _admit_available()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return failures


def select_trials_rows(
    rows: list[dict[str, Any]], task_ids: list[str] | None
) -> list[dict[str, Any]]:
    """Rows this launch runs (``--task-id`` narrows them)."""
    if not task_ids:
        return rows
    from nika.workflows.benchmark.trials import parse_task_selector, task_id_for_row

    wanted = {parse_task_selector(selector)[0] for selector in task_ids}
    return [row for row in rows if task_id_for_row(row) in wanted]


def run_benchmark_trials(
    benchmark_file: str | None,
    agent_type: str,
    llm_provider: str | None,
    model: str | None,
    max_steps: int | None,
    *,
    n_trials: int = 1,
    batch_size: int = 1,
    heavy_batch_size: int = 1,
    result_dir: str | None = None,
    resume: bool = True,
    session_tag: str | None = None,
    case_timeout: int = 0,
    continue_on_error: bool = False,
    retry_passes: int = 0,
    release_meta: dict | None = None,
    task_ids: list[str] | None = None,
    yes: bool = False,
    verbose: bool = False,
    output_mode: OutputMode = "human",
    plan_header: str | None = None,
    job: dict[str, Any] | None = None,
    check_images: bool = True,
    skip_licensed: bool = False,
    device_profiles: list[str] | None = None,
    all_trials: list[Trial] | None = None,
) -> None:
    """Run cases × ``n_trials`` under ``{result_dir}/trials/`` (shared batch kernel).

    ``job`` is a release run config already checked against any existing one
    (``run_benchmark_from_release``). Without it (``--config``), an ad-hoc run
    config is built and checked the same way, so ``--resume`` refuses to mix
    agents/models/timeouts in one result dir. Either is written only after the
    user confirms the plan. A release run passes its trial grid as
    ``all_trials`` instead of a ``benchmark_file``.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    if heavy_batch_size < 1:
        raise ValueError("heavy_batch_size must be >= 1")
    if n_trials < 1:
        raise ValueError("n_trials must be >= 1")
    if retry_passes < 0:
        raise ValueError("retry_passes must be >= 0")
    if retry_passes and not continue_on_error:
        continue_on_error = True

    global _interrupt_cleanup_active
    _interrupt_cleanup_active = False

    # Quiet MCP/httpx before lab deploy and agent work (default CLI UX).
    quiet_third_party_logging()

    rows: list[dict[str, Any]] = []
    if all_trials is None:
        if benchmark_file is None:
            raise ValueError("A benchmark file or a trial grid is required")
        rows = load_benchmark_input(benchmark_file)
        if skip_licensed or device_profiles:
            from nika.workflows.benchmark.licensed import select_rows

            rows = select_rows(
                rows, skip_licensed=skip_licensed, device_profiles=device_profiles
            )
        if not rows:
            print(f"No benchmark rows found in {benchmark_file}")
            return
        if check_images:
            from nika.remote.config import is_remote_enabled

            if not is_remote_enabled():
                from nika.workflows.benchmark.licensed import require_licensed_images

                require_licensed_images(select_trials_rows(rows, task_ids))
        all_trials = expand_trials(rows, n_trials)
    release_meta = dict(release_meta or {})

    # ``all_trials`` is the job's full grid; ``trials`` is what this launch
    # runs. ``--task-id`` only narrows the launch, never the job's scope.
    trials = select_trials(all_trials, task_ids) if task_ids else all_trials
    case_count = len({trial.case_key for trial in trials})

    results_root = resolve_results_root(result_dir)
    is_release = job is not None
    if job is None:
        job = merge_run_config(
            existing=load_run_config(results_root),
            proposed={
                "benchmark_id": None,
                "version": None,
                "split": None,
                "benchmark_ref": str(benchmark_file),
                **build_run_identity(
                    agent_type=agent_type,
                    model=model,
                    llm_provider=llm_provider,
                    max_steps=max_steps,
                    n_trials=n_trials,
                    case_timeout_sec=case_timeout,
                    official=False,
                ),
            },
        )
        job["case_count"] = len(rows)
        release_meta = {**job, **release_meta}
    # Legacy scoped-run fields: they shrank the job to one launch's selection.
    job.pop("task_ids", None)
    job.pop("planned_trial_count", None)
    run_id = (
        release_meta.get("run_id") or release_meta.get("job_id") or job.get("run_id")
    )
    inspect_url: str | None = None
    dashboard_url: str | None = None

    def _emit_report() -> None:
        """Print the visual summary for the finished run.

        Best-effort: a completed run must not fail because reporting did.
        """
        try:
            from rich.console import Console

            from nika.utils.session_artifacts import iter_session_dirs
            from nika.workflows.eval.render import render_summary_report
            from nika.workflows.eval.report import build_summary_report

            report = build_summary_report(
                iter_session_dirs(str(results_root)),
                result_dir=results_root,
                n_trials_expected=len(all_trials),
            )
            if report.n_trials_present:
                summary_console = (
                    Console(force_terminal=False, no_color=True)
                    if output_mode == "agent"
                    else None
                )
                render_summary_report(
                    report,
                    metric=report.primary_metric,
                    console=summary_console,
                )
        except Exception as report_error:  # noqa: BLE001 - reporting is advisory
            print(f"WARNING: could not render run summary: {report_error}")
        print_inspect_hint(results_root, url=inspect_url, output_mode=output_mode)
        if dashboard_url:
            print_dashboard_link({"url": dashboard_url}, output_mode=output_mode)
        print_deferred_warnings(output_mode=output_mode)

    selected_ids = {trial.trial_id for trial in trials}
    unselected = [trial for trial in all_trials if trial.trial_id not in selected_ids]
    unselected_pending: int | None = None

    def _job_pending(pending: list[int]) -> int:
        """Pending trials across the full grid, given this launch's ``pending``.

        Trials outside a ``--task-id`` selection are not touched by this
        launch, so they are scanned once and reused.
        """
        nonlocal unselected_pending
        if unselected_pending is None:
            unselected_pending = (
                len(
                    scan_trials(
                        trials=unselected,
                        result_dir=results_root,
                        resume=True,
                        announce=False,
                        mutate=False,
                    )[1]
                )
                if unselected
                else 0
            )
        return len(pending) + unselected_pending

    def _refresh_progress(pending: list[int], *, status: str = "running") -> None:
        if not run_id:
            return
        total = len(all_trials)
        job_pending = _job_pending(pending)
        update_progress(
            str(run_id),
            result_dir=results_root,
            total_trials=total,
            completed_trials=max(0, total - job_pending),
            pending_trials=job_pending,
            status=status,
            release_meta=release_meta,
        )

    def _finish_progress(pending: list[int]) -> None:
        if not run_id:
            return
        _refresh_progress(pending, status="finished")

    from nika.run_config.loader import get_run_config
    from nika.workflows.benchmark.endpoint import (
        EndpointBackoff,
        EndpointUnavailable,
        probe_model,
    )

    endpoint_guard = EndpointBackoff(
        get_run_config().benchmark,
        lambda timeout: probe_model(
            llm_provider, model, timeout, agent_type=agent_type
        ),
    )

    def _run_pending(
        pending: list[int], *, progress: BenchmarkProgress | None
    ) -> list[str]:
        # Count once per pass, then update per finished trial: no full rescan,
        # and in-flight trial slots are never read-modify-written here.
        pending_set = set(pending)
        completed_ids = {
            trial.trial_id
            for index, trial in enumerate(trials)
            if index not in pending_set
            and is_valid_trial(
                trial_dir(results_root, trial.case_key, trial.trial_index)
            )
        }

        def _refresh_after_trial(trial: Trial) -> None:
            if not run_id:
                return
            if is_valid_trial(
                trial_dir(results_root, trial.case_key, trial.trial_index)
            ):
                completed_ids.add(trial.trial_id)
            total = len(all_trials)
            # Unselected trials that are already done, plus this launch's.
            done_elsewhere = len(unselected) - _job_pending([])
            completed = done_elsewhere + len(completed_ids)
            update_progress(
                str(run_id),
                result_dir=results_root,
                total_trials=total,
                completed_trials=completed,
                pending_trials=max(0, total - completed),
                status="running",
                release_meta=release_meta,
            )

        batch = [trials[index] for index in pending]
        return _run_trials_batch(
            batch,
            continue_on_error=continue_on_error,
            case_timeout=case_timeout,
            agent_type=agent_type,
            llm_provider=llm_provider,
            model=model,
            max_steps=max_steps,
            result_dir=str(results_root),
            session_tag=session_tag,
            release_meta=release_meta,
            max_workers=batch_size,
            heavy_batch_size=heavy_batch_size,
            verbose=verbose,
            progress=progress,
            on_trial_finished=_refresh_after_trial,
            endpoint_guard=endpoint_guard,
        )

    # Preflight plan only — do not clear/cleanup slots until the user confirms.
    # announce=False: the Plan below owns the resume summary (no skip/path spam).
    _, plan_pending = scan_trials(
        trials=trials,
        result_dir=results_root,
        resume=resume,
        verbose=verbose,
        announce=False,
        mutate=False,
    )
    pending_set = set(plan_pending)
    print_run_plan(
        RunPlan(
            total_trials=len(trials),
            pending_count=len(plan_pending),
            skipped_count=len(trials) - len(plan_pending),
            agent_type=agent_type,
            model=model,
            result_dir=str(results_root),
            pending_labels=[trials[i].label for i in plan_pending],
            skipped_labels=[
                trials[i].label for i in range(len(trials)) if i not in pending_set
            ],
            header=plan_header,
            batch_size=batch_size,
            heavy_batch_size=heavy_batch_size,
            case_count=case_count,
            n_trials=n_trials,
        ),
        output_mode=output_mode,
        **({"max_labels": 10_000} if verbose else {}),
    )
    if not plan_pending:
        _finish_progress([])
        _emit_report()
        return
    if not confirm_run(yes=yes):
        print("Aborted.")
        return
    from nika.agents.registry import get_agent_spec

    if get_agent_spec(agent_type).template is not None:
        from nika.agents.sandbox.backend import get_backend
        from nika.agents.sandbox.config import resolve_sandbox_config

        get_backend(resolve_sandbox_config()).preflight()

    # Confirmed: persist the run config, then pull sandbox images once per job
    # before any case/lab deploy so parallel trials do not race on the first
    # ``sbx create`` Docker Hub pull.
    if is_release:
        write_job_metadata(results_root, job)
    else:
        write_json_atomic(results_root / RUN_CONFIG_FILENAME, job, sort_keys=True)
    if run_id:
        # Named after the run's creation, which a resume keeps.
        run_name = run_display_name(
            job.get("model"), job.get("agent_type"), job.get("created_at")
        )
        write_progress(
            str(run_id),
            result_dir=results_root,
            status="running",
            total_trials=len(all_trials),
            completed_trials=len(all_trials) - _job_pending(plan_pending),
            pending_trials=_job_pending(plan_pending),
            benchmark_id=job.get("benchmark_id"),
            version=job.get("version"),
            agent_type=job.get("agent_type"),
            model=job.get("model"),
            run_name=run_name,
        )
        dashboard_url = _share_dashboard(
            str(run_id),
            results_root,
            run_name=run_name,
            monitoring=_start_progress_monitoring(),
            output_mode=output_mode,
        )
    if check_images:
        from nika.agents.sandbox.backend import prepare_sandbox_templates

        images = prepare_sandbox_templates([agent_type])
        from nika.net_env.utils.kathara.docker_files.docker_images import (
            ensure_nika_docker_images,
        )

        ensure_nika_docker_images(images)

    if firecracker_enabled():
        # VM copies left by a crashed earlier launch on this result dir.
        for orphan in reap_orphan_trials(str(results_root)):
            print(f"[firecracker] released VM copy left by trial {orphan}")

    # Confirmed: mutate slots (clear --no-resume / clean incomplete) then run.
    _, initial_pending = scan_trials(
        trials=trials,
        result_dir=results_root,
        resume=resume,
        verbose=verbose,
        announce=False,
        mutate=True,
    )
    _refresh_progress(initial_pending)
    if not initial_pending:
        _finish_progress([])
        _emit_report()
        return
    if firecracker_enabled():
        # Build every lab image first: trials then only restore, and their
        # case timeout never includes a build.
        prebuild_images([trials[i] for i in initial_pending], max_parallel=batch_size)

    failures: list[str] = []
    pending = initial_pending
    try:
        inspect_url = _maybe_start_inspect(results_root, output_mode=output_mode)
        with BenchmarkProgress(
            len(trials),
            initial_completed=len(trials) - len(initial_pending),
            agent_type=agent_type,
            model=model,
            case_count=case_count,
            n_trials=n_trials,
            inspect_url=inspect_url,
            dashboard_url=dashboard_url,
            output_mode=output_mode,
        ) as progress:
            for attempt in range(retry_passes + 1):
                if attempt > 0:
                    _root, pending = scan_trials(
                        trials=trials,
                        result_dir=results_root,
                        resume=True,
                        verbose=verbose,
                        announce=False,
                    )
                    progress.set_completed(len(trials) - len(pending))
                    _refresh_progress(pending)
                if not pending:
                    if attempt > 0:
                        print("\nAll trials completed after retries.")
                    _finish_progress([])
                    break
                if attempt > 0:
                    print(
                        f"\n[retry {attempt}/{retry_passes}] retrying "
                        f"{len(pending)} incomplete trial(s)"
                    )
                failures = _run_pending(pending, progress=progress)
                # agent_failed trials count as complete; only incomplete remain.
                # Read-only: a failed slot keeps its nika.jsonl so the user can
                # see why it died. The next pass's scan clears it before re-running.
                _root, still_pending = scan_trials(
                    trials=trials,
                    result_dir=results_root,
                    resume=True,
                    verbose=verbose,
                    announce=False,
                    mutate=False,
                )
                _refresh_progress(still_pending)
                if not still_pending:
                    if attempt > 0:
                        print("\nAll trials completed after retries.")
                    _finish_progress([])
                    break
                if not failures and still_pending:
                    # agent_failed trials count as complete; remaining pending
                    # means incomplete artifacts after the pass.
                    failures = [
                        f"incomplete trial {trials[i].trial_id}" for i in still_pending
                    ]
                if attempt > 0 and len(still_pending) >= len(pending):
                    print(
                        f"\nRetry made no progress ({len(still_pending)} trial(s) still "
                        "incomplete); stopping retries."
                    )
                    break
    except (KeyboardInterrupt, EndpointUnavailable) as error:
        print(
            "\nRun aborted. Cleaning up running benchmark sessions "
            f"under {results_root}…"
        )
        cleanup_benchmark_interrupt(
            results_root, signal_workers=isinstance(error, EndpointUnavailable)
        )
        if run_id:
            try:
                _root, pending = scan_trials(
                    trials=trials,
                    result_dir=results_root,
                    resume=True,
                    verbose=verbose,
                    announce=False,
                    mutate=False,
                )
                _refresh_progress(pending, status="aborted")
            except Exception:  # noqa: BLE001 - progress is advisory
                pass
        raise

    _, final_pending = scan_trials(
        trials=trials,
        result_dir=results_root,
        resume=True,
        verbose=verbose,
        announce=False,
        mutate=False,
    )
    _finish_progress(final_pending)
    if firecracker_enabled():
        clean_after_run(trials)

    if failures:
        print(
            f"\n{len(failures)} trial(s) still FAILED "
            "(re-run the same command with --resume to retry only incomplete trials):"
        )
        for message in failures:
            print(f"  - {message.splitlines()[0]}")

    _emit_report()


def run_benchmark_from_release(
    release_ref: str,
    agent_type: str,
    llm_provider: str | None,
    model: str | None,
    max_steps: int | None,
    *,
    split: SplitName | str = "test",
    batch_size: int = 1,
    heavy_batch_size: int = 1,
    result_dir: str | None = None,
    resume: bool = True,
    session_tag: str | None = None,
    case_timeout: int | None = None,
    continue_on_error: bool = True,
    retry_passes: int = 0,
    check_images: bool = True,
    release: BenchmarkRelease | None = None,
    task_ids: list[str] | None = None,
    yes: bool = False,
    verbose: bool = False,
    output_mode: OutputMode = "human",
) -> None:
    """Run a frozen ``nika-bench`` release split after preflight validation.

    Official release runs default to ``continue_on_error=True`` so a single
    trial failure does not abort the job; pass False (CLI ``--abort-on-error``)
    to stop on the first error.
    """
    resolved_split = normalize_split(split, default="test")
    # The manifest alone: the release's benchmark engine owns its tasks.
    resolved = release or load_release(
        release_ref, split=resolved_split, read_tasks=False
    )
    if resolved.split != resolved_split:
        resolved = load_release(release_ref, split=resolved_split, read_tasks=False)
    results_root = resolve_results_root(result_dir)
    # Settings need only the manifest: check them before the benchmark engine
    # starts, which can mean building its image.
    check_run_settings(resolved, agent_type=agent_type)
    for selector in task_ids or []:
        parse_task_selector(selector)
    n_trials = resolved.n_trials
    try:
        drift, reference = official_release_drift(
            load_release(release_ref, split=resolved_split, read_tasks=None)
        )
    except (ReleaseError, ValueError) as exc:
        print(f"Skipped the official release check for {resolved.ref}: {exc}")
    else:
        if drift.drifted and not confirm_release_drift(
            describe_drift(resolved, drift, reference), yes=yes
        ):
            print("Aborted.")
            return
    from nika.remote.config import is_remote_enabled

    # A pinned engine on NIKA Remote deploys labs there, so they need images there.
    lab_host_images = (
        check_images
        and is_remote_enabled()
        and resolved.manifest.get("engine") is not None
    )
    vm_engine = firecracker_enabled() and resolved.manifest.get("engine") is not None
    images = list(resolved.images.get("required") or [])
    with ExitStack() as stack:
        pinned_engine = stack.enter_context(
            release_engine(
                resolved.manifest.get("engine"),
                results_root=results_root,
                name=resolved.version,
                split=resolved.split,
                images=images if lab_host_images or vm_engine else None,
            )
        )
        engine = benchmark_engine()
        description = engine.describe(resolved.version)
        verify_engine(resolved, description)
        try:
            task_list = engine.list_tasks(resolved.version, resolved.split)
        except EngineError as exc:
            raise ReleaseError(
                f"The benchmark engine of {resolved.ref} could not list its "
                f"{resolved.split!r} tasks: {exc}"
            ) from exc
        verify_task_list(resolved, task_list)
        if vm_engine:
            # Release the preflight VM before admitting disposable trial VMs.
            stack.close()
        resolved = replace(resolved, case_count=len(task_list.tasks))
        tasks = task_list.tasks
        if is_task_release(resolved.version) and not task_ids:
            tasks = [task for task in tasks if task.slice != "vendor_twin"]
        all_trials = expand_task_trials(
            tasks,
            n_trials,
            # Only the in-process engine snapshots a deployed lab.
            rows=release_task_rows(resolved.version, resolved.split)
            if firecracker_enabled() and pinned_engine is None
            else None,
        )
        if vm_engine:
            assert pinned_engine is not None
            all_trials = [
                replace(
                    t,
                    engine_vm=engine_variant(
                        pinned_engine["image"],
                        resolved.version,
                        resolved.split,
                        images,
                        t.task.scenario,
                    ),
                )
                for t in all_trials
            ]
        planned = select_trials(all_trials, task_ids) if task_ids else None
        # With Firecracker execution, labs (and their images) live in the lab images.
        # A lab-host engine gets the release's images on the lab host instead.
        if check_images and not firecracker_enabled() and not lab_host_images:
            if is_task_release(resolved.version):
                from nika.workflows.benchmark.licensed import require_licensed_images

                rows = release_task_rows(resolved.version, resolved.split)
                selected = [
                    rows[key]
                    for key in dict.fromkeys(
                        trial.case_key
                        for trial in (planned if planned is not None else all_trials)
                    )
                ]
                require_licensed_images(selected)
                ensure_release_images(resolved, collect_images_for_cases(selected))
            else:
                ensure_release_images(resolved)

        # Timeout is operational (run config / CLI), not a release pin.
        if case_timeout is None:
            from nika.run_config.schema import BenchmarkSettings

            case_timeout = int(
                BenchmarkSettings.model_fields["case_timeout_sec"].default
            )
        effective_timeout = int(case_timeout)
        official = True

        proposed = build_job_metadata(
            resolved,
            agent_type=agent_type,
            model=model,
            llm_provider=llm_provider,
            max_steps=max_steps,
            n_trials=n_trials,
            case_timeout_sec=effective_timeout,
            official=official,
            engine=description,
            pinned_engine=pinned_engine,
        )
        existing = load_run_config(results_root)
        job = merge_run_config(existing=existing, proposed=proposed)
        if planned is not None:
            case_count = len({trial.case_key for trial in planned})
            scope = f"{case_count} cases, {len(planned)} trials"
        else:
            scope = f"{resolved.case_count} cases × {n_trials} trials"
        job_path = results_root / RUN_CONFIG_FILENAME
        plan_header = (
            f"Release {resolved.ref} split={resolved.split} "
            f"({scope}, "
            f"official={official}, continue_on_error={continue_on_error}) → {job_path}"
        )

        run_benchmark_trials(
            benchmark_file=None,
            all_trials=all_trials,
            agent_type=agent_type,
            llm_provider=llm_provider,
            model=model,
            max_steps=max_steps,
            n_trials=n_trials,
            batch_size=batch_size,
            heavy_batch_size=heavy_batch_size,
            result_dir=str(results_root),
            resume=resume,
            session_tag=session_tag,
            case_timeout=effective_timeout,
            continue_on_error=continue_on_error,
            retry_passes=retry_passes,
            # Trials pass the release's access policy to the engine's gateway.
            release_meta={**job, RELEASE_ACCESS_KEY: resolved.access.model_dump()},
            task_ids=task_ids,
            yes=yes,
            verbose=verbose,
            output_mode=output_mode,
            plan_header=plan_header,
            job=job,
            check_images=check_images,
        )
