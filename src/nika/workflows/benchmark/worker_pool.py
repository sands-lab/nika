"""Trial worker process lifecycle, timeout enforcement, and interrupt cleanup."""

from __future__ import annotations

import logging
import secrets
import signal
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Unpack

from nika.benchmark_engine import benchmark_engine
from nika.config import BENCHMARK_DIR, resolve_results_root
from nika.engine_protocol import TrialHandle
from nika.execution import session_close
from nika.firecracker import firecracker_enabled
from nika.firecracker.trial import release_trial
from nika.release.catalog import local_engine_release, releases_dir
from nika.run_config.loader import get_run_config
from nika.utils.lifecycle import close_open_stages
from nika.utils.session_artifacts import (
    ENGINE_RECORD_KEY,
    is_artifact_id,
    last_session_error,
    normalize_session_status,
    update_run_json,
    write_json_atomic,
)
from nika.utils.session_store import SessionStore
from nika.workflows.benchmark import trial_execution
from nika.workflows.benchmark.attempt import (
    TrialChanged,
    WorkerState,
    claim,
    claimed,
    cleanup_claims,
    identity,
    owns_registration,
    record_launch,
    slot_lease,
    verify_claim,
)
from nika.workflows.benchmark.display import BenchmarkProgress, apply_worker_warning_env
from nika.workflows.benchmark.outcomes import COUNTED_OUTCOMES, is_signal_exit_code
from nika.workflows.benchmark.resume import trial_runtime, trial_slot_record
from nika.workflows.benchmark.trial_record import stop_trial
from nika.workflows.benchmark.trials import (
    Trial,
    has_valid_submission,
    heal_trial_outcome,
    is_finalized_failure,
    is_valid_trial,
    store_session_id_for_trial,
    trial_dir,
    trial_ready,
)

_WORKER_INTERRUPT_GRACE_SEC = 60


@contextmanager
def _defer_start_interrupt() -> Iterator[None]:
    """Spawn can create a child before Process.start() publishes its PID."""
    if (
        threading.current_thread() is not threading.main_thread()
        or signal.getsignal(signal.SIGINT) is not signal.default_int_handler
    ):
        yield
        return

    interrupted = False

    def defer(*_: object) -> None:
        nonlocal interrupted
        interrupted = True

    # Blocking SIGINT at the OS level would pass the mask on to the child.
    try:
        signal.signal(signal.SIGINT, defer)
        yield
    finally:
        signal.signal(signal.SIGINT, signal.default_int_handler)
        if interrupted:
            raise KeyboardInterrupt


def _stop_worker(proc: Any, *, grace_sec: float = _WORKER_INTERRUPT_GRACE_SEC) -> None:
    """SIGTERM one worker, let its cleanup (lab undeploy) run, then SIGKILL."""
    if not proc.is_alive():
        return
    proc.terminate()
    proc.join(grace_sec)
    if proc.is_alive():
        proc.kill()
        proc.join(5)


class TrialWorkers:
    """Only the batch that launched a worker can cancel it."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.active: set[Any] = set()
        # The child publishes its claim before doing work on the trial record.
        # A zero exit flag alone never establishes ownership.
        self.started: dict[str, Any] = {}
        self.claims: dict[str, Any] = {}
        self.launchers: dict[str, threading.Event] = {}
        self.cancelled = False

    def cleanup_slots(self) -> set[str]:
        # stop() may join a child before its launcher thread runs finally.
        with self.lock:
            return {
                slot
                for slot, state in self.started.items()
                if state is None
                or (
                    state.value == WorkerState.ACTIVE and claimed(self.claims.get(slot))
                )
            }

    def collected(self, trial_id: str) -> None:
        """Keep only outstanding workers' shared memory and launcher events."""
        with self.lock:
            self.started.pop(trial_id, None)
            self.claims.pop(trial_id, None)
            self.launchers.pop(trial_id, None)

    def stop(self, *, signal_first: bool) -> None:
        # Ctrl+C has already signalled the children. Other aborts need SIGTERM.
        with self.lock:
            self.cancelled = True
            procs = list(self.active)
        alive = [p for p in procs if p.is_alive()]
        if alive:
            if signal_first:
                for proc in alive:
                    try:
                        proc.terminate()
                    except Exception:  # noqa: BLE001 - continue stopping workers
                        logging.getLogger(__name__).debug(
                            "Could not terminate trial worker", exc_info=True
                        )
            # SIGKILL mid-undeploy leaks half-removed labs; give cleanup time.
            print(
                f"Waiting up to {_WORKER_INTERRUPT_GRACE_SEC}s for {len(alive)} trial "
                "worker(s) to undeploy their labs (Ctrl+C again to skip)…"
            )
            deadline = time.monotonic() + _WORKER_INTERRUPT_GRACE_SEC
            try:
                for proc in alive:
                    try:
                        proc.join(max(0.0, deadline - time.monotonic()))
                    except OSError as exc:
                        print(f"WARNING: could not wait for trial worker: {exc}")
            except KeyboardInterrupt:
                pass
        for proc in procs:
            try:
                _stop_worker(proc, grace_sec=10)
            except Exception:  # noqa: BLE001 - continue stopping workers
                logging.getLogger(__name__).debug(
                    "Could not stop trial worker", exc_info=True
                )


def _ensure_sandbox_hooks() -> None:
    from nika.agents.sandbox.backend import ensure_sandbox_hooks_registered
    from nika.metrics.stack import ensure_monitoring_hooks_registered

    ensure_sandbox_hooks_registered()
    ensure_monitoring_hooks_registered()


def cleanup_benchmark_interrupt(
    result_dir: str | Path | None,
    *,
    trial_ids: set[str] | None = None,
) -> int:
    """Stop interrupted sessions and mark incomplete slots after workers exit."""
    if result_dir is None:
        return 0
    _ensure_sandbox_hooks()
    root = resolve_results_root(result_dir).resolve()
    trials = root / "trials"
    if trials.is_symlink() or not trials.is_dir():
        return 0
    store: SessionStore | None = None
    try:
        store = SessionStore()
        running = store.list_running_sessions()
    except Exception as error:  # noqa: BLE001 - continue interrupt cleanup
        print(f"WARNING: could not list running sessions after interrupt: {error}")
        running = []

    closed = 0
    owners: dict[Path, dict | None] = {}
    for row in running:
        sid = str(row.get("session_id") or "")
        if not is_artifact_id(sid):
            continue
        try:
            raw_dir = row.get("session_dir")
            slot = Path(raw_dir).resolve() if raw_dir else trials / sid
            if slot == root and trial_ids is None and cleanup_claims.get() is None:
                # Historical index rows can name the job itself. Never undeploy it.
                session_close.close_session(
                    session_id=sid, undeploy=False, session_dir=root
                )
                closed += 1
            elif slot.parent == trials:
                owners[slot] = row if slot not in owners else None
        except Exception as error:  # noqa: BLE001 - continue resolving other sessions
            print(f"WARNING: could not resolve interrupted session {sid}: {error}")

    try:
        slots = list(trials.iterdir())
    except OSError as error:
        print(f"WARNING: could not inspect interrupted trials: {error}")
        return closed
    for slot in slots:
        if trial_ids is not None and slot.name not in trial_ids:
            continue
        meta = trial_slot_record(slot)
        claims = cleanup_claims.get()
        if claims is not None and (not meta or identity(meta) != claims.get(slot.name)):
            continue
        owner = owners.get(slot, {})
        if (
            not slot.is_dir()
            or meta is None
            or owner is None
            or meta.get("outcome") in COUNTED_OUTCOMES
        ):
            continue
        try:
            with slot_lease(slot), slot_lease(slot, worker=True):
                # A worker may have finished between the scan and taking both leases.
                if trial_slot_record(slot) != meta:
                    continue
                # A Remote worker can fail to abort without ever registering
                # locally. Only retry its stop for a verified launcher claim.
                if (
                    not owner
                    and ENGINE_RECORD_KEY in meta
                    and meta.get("status") == "running"
                ):
                    if claims is None or store is None or firecracker_enabled():
                        continue
                    owner = meta
                if owner and store is not None:
                    sid = owner["session_id"]
                    trial_runtime(store, sid, slot, meta)
                    stop_trial(
                        benchmark_engine(),
                        TrialHandle(
                            session_id=sid,
                            trial_dir=str(slot),
                            agent_session_id=meta.get("agent_session_id"),
                        ),
                        created_at=meta.get("created_at"),
                        status="aborted",
                    )
                    print(f"cleaned up interrupted session {sid} (lab undeployed)")
                    current = trial_slot_record(slot)
                    if (
                        current is None
                        or current.get("outcome") in COUNTED_OUTCOMES
                        or identity(current) != identity(meta)
                    ):
                        continue
                # A worker may have unregistered and written a premature finish.
                elif not meta or normalize_session_status(meta) == "aborted":
                    continue
                trial_execution.mark_session_aborted(slot, **identity(meta))
                closed += 1
        except Exception as error:  # noqa: BLE001 - continue cleaning other slots
            print(f"WARNING: could not clean up interrupted slot {slot}: {error}")
    return closed


def record_worker_crash(
    results_root: Path,
    session_dir: Path,
    *,
    exit_code: int | None,
    last_error: str | None,
    update_trial: bool = True,
) -> None:
    signal_number = None
    if exit_code is not None and is_signal_exit_code(exit_code):
        signal_number = -exit_code if exit_code < 0 else exit_code - 128
    crash = {"exit_code": exit_code, "signal": signal_number, "last_error": last_error}
    # Resume clears the trial directory. Keep the latest crash at the run root.
    report_path = results_root / "worker-crashes" / f"{session_dir.name}.json"
    try:
        if report_path.parent.is_symlink():
            raise OSError("linked crash report directory")
        write_json_atomic(report_path, crash)
    except OSError as error:
        print(f"WARNING: could not write worker crash report {report_path}: {error}")
    owner = claimed(claim.get()) if update_trial else None
    if not owner:
        return

    def stamp(meta):
        if identity(meta) == owner:
            meta.update(worker_crash=crash)
            return None
        return False

    try:
        with SessionStore().mutation_lock():
            update_run_json(session_dir, stamp)
    except OSError as error:
        print(f"WARNING: could not record worker crash in {session_dir}: {error}")


def _recover_registration(slot: Path, sid: str, nonce: str) -> bool:
    _ensure_sandbox_hooks()
    with slot_lease(slot, worker=True):
        store = SessionStore()
        with store.generation_guard(sid):
            try:
                runtime = store.get_session(sid)
            except FileNotFoundError:
                return False
            published = trial_slot_record(slot)
            if (
                published
                and published.get("agent_session_id")
                and published.get("agent_session_id") == runtime.get("agent_session_id")
                and published.get("session_id") == sid
                and runtime.get("session_dir")
                and Path(runtime["session_dir"]).resolve() == slot.resolve()
            ):
                return False  # The parent verifies the full published claim, including on pinned engines.
            if not owns_registration(slot, runtime, nonce):
                raise TrialChanged("Runtime does not belong to this launcher")
            if published != {}:
                return False
            session_close.close_session(
                session_id=sid,
                expected_agent_session_id=runtime["agent_session_id"],
                expected_session_dir=slot,
                status="aborted",
            )
            return True


def run_trial_with_timeout(
    trial: Trial,
    *,
    case_timeout: int,
    isolate: bool = False,
    workers: TrialWorkers | None = None,
    verbose: bool = False,
    progress: BenchmarkProgress | None = None,
    **options: Unpack[trial_execution.WorkerOptions],
) -> None:
    """Isolate timed, concurrent and potentially scheduled trials in child processes."""
    _ensure_sandbox_hooks()
    workers = workers or TrialWorkers()
    result_dir = options["result_dir"]
    # A schedule's timeline runs in a worker process; a release task may have
    # one, which only its engine knows.
    may_schedule = trial.row is None or trial.row.get("schedule") is not None
    if case_timeout <= 0 and not isolate and not may_schedule:
        # In-process: Live can receive phase hooks directly.
        trial_execution.execute_trial(
            trial, progress=progress, verbose=verbose, **options
        )
        return

    # Spawn workers cannot push phase updates to the parent.
    if progress is not None:
        progress.set_phase(trial.trial_id, "deploy")
        progress.set_phase(trial.trial_id, "agent")

    import multiprocessing

    from nika.benchmark_engine.client import EngineClient
    from nika.workflows.benchmark._trial_worker import run_trial_worker

    kwargs: dict[str, Any] = dict(options, verbose=verbose)
    current_releases_dir = releases_dir()
    if current_releases_dir != BENCHMARK_DIR / "releases":
        kwargs["releases_root"] = str(current_releases_dir)
    if selected := local_engine_release.get():
        kwargs["local_release"] = selected

    apply_worker_warning_env()
    ctx = multiprocessing.get_context("spawn")
    # Spawn worker must not receive the Live progress object.
    # Pass the selected HTTP client only to the trial worker. Local engines
    # own live resources and must be constructed inside the worker.
    engine = benchmark_engine()
    # A child can die before it publishes an identity or after releasing it.
    worker_state = ctx.RawValue("b", WorkerState.ACTIVE)
    attempt_claim = ctx.RawArray("c", 4096)
    vm_generation = secrets.token_hex(16)
    recovery_attempted = False
    sid = store_session_id_for_trial(trial.trial_id, result_dir) or trial.trial_id
    results_root = resolve_results_root(result_dir)
    session_dir = trial_dir(results_root, trial.case_key, trial.trial_index)

    def release_vm() -> None:
        try:
            disposed = release_trial(sid, generation=vm_generation)
        except KeyboardInterrupt:
            worker_state.value = WorkerState.OWNERSHIP_LOST
            raise
        except Exception as exc:
            # Exclude this slot from both retries and interrupt cleanup.
            worker_state.value = WorkerState.OWNERSHIP_LOST
            raise TrialChanged(
                f"[{trial.trial_id}] Cannot confirm VM disposal: {exc}"
            ) from exc
        if not disposed:
            worker_state.value = WorkerState.OWNERSHIP_LOST
            raise TrialChanged(f"[{trial.trial_id}] VM generation changed")

    def stop_engine_attempt(engine: EngineClient) -> None:
        """Stop a deployment that can outlive its worker in a separate engine."""
        try:
            engine.stop_attempt(
                TrialHandle(session_id=sid, trial_dir=str(session_dir)),
                vm_generation,
                wait=not workers.cancelled,
            )
        except Exception as exc:
            worker_state.value = WorkerState.OWNERSHIP_LOST
            raise TrialChanged(
                f"[{trial.trial_id}] Cannot confirm that the engine stopped: {exc}"
            ) from exc

    def recover_after_exit() -> None:
        """Dispose of the VM and any deployment the worker never published."""
        nonlocal recovery_attempted
        recovery_attempted = True
        if firecracker_enabled():
            release_vm()
        if worker_state.value != WorkerState.ACTIVE:
            return
        published = trial_slot_record(session_dir)
        if isinstance(engine, EngineClient) and (
            not published or not published.get("agent_session_id")
        ):
            stop_engine_attempt(engine)
            if workers.cancelled:
                return  # The engine finishes the stop. Resume verifies it.
        try:
            _recover_registration(session_dir, sid, vm_generation)
        except TrialChanged:
            worker_state.value = WorkerState.OWNERSHIP_LOST
            raise
        except Exception as exc:
            worker_state.value = WorkerState.OWNERSHIP_LOST
            raise TrialChanged(
                f"[{trial.trial_id}] Cannot confirm local stop: {exc}"
            ) from exc

    def report_cleanup_error(interrupt: KeyboardInterrupt, error: Exception) -> None:
        note = f"Trial {trial.trial_id} cleanup failed: {error}"
        interrupt.add_note(note)
        # On Ctrl+C the scheduler drains launchers without reading their futures.
        logging.getLogger(__name__).warning("%s", note)

    workers.claims[trial.trial_id] = attempt_claim
    proc = ctx.Process(
        target=run_trial_worker,
        kwargs={
            "trial": trial,
            "engine": engine if isinstance(engine, EngineClient) else None,
            "config": get_run_config(),
            "worker_state": worker_state,
            "attempt_claim": attempt_claim,
            "vm_generation": vm_generation,
            **kwargs,
        },
    )

    def finish_worker() -> None:
        # Startup can be interrupted after the child exists. Joining or writing
        # the timeout event can also fail before the normal stop path.
        try:
            if proc.pid is not None:
                _stop_worker(proc)
        finally:
            with workers.lock:
                workers.active.discard(proc)
                if worker_state.value != WorkerState.ACTIVE:
                    workers.started.pop(trial.trial_id, None)
            # An interrupted start or join can bypass normal crash recovery.
            if (
                proc.pid is not None
                and not recovery_attempted
                and worker_state.value != WorkerState.OWNERSHIP_LOST
                and not proc.is_alive()
            ):
                recover_after_exit()

    if workers.cancelled:
        raise KeyboardInterrupt
    interruption: KeyboardInterrupt | None = None
    try:
        with workers.lock:
            if workers.cancelled:
                raise KeyboardInterrupt
            record_launch(session_dir, vm_generation)
            with _defer_start_interrupt():
                proc.start()
                if claim.get() is not None:
                    workers.launchers[trial.trial_id] = threading.Event()
                workers.active.add(proc)
                workers.started[trial.trial_id] = worker_state
        try:
            # Registration and cancellation use the same lock.
            if not workers.cancelled:
                proc.join(case_timeout if case_timeout > 0 else None)
        except KeyboardInterrupt:
            # The worker got SIGINT too; give it the same grace to undeploy.
            workers.stop(signal_first=False)
            raise
        # Parent is stopping workers (Ctrl+C / --abort-on-error); do not stamp
        # an outcome — leave the trial incomplete for --resume.
        if workers.cancelled:
            raise KeyboardInterrupt
        timed_out = proc.is_alive()
        if timed_out:
            if case_timeout > 0:
                if expected := claimed(attempt_claim):
                    try:
                        verify_claim(session_dir, expected)
                    except TrialChanged:
                        worker_state.value = WorkerState.OWNERSHIP_LOST
                        raise
                    close_open_stages(
                        session_dir,
                        "timeout",
                        error=f"case timeout ({case_timeout}s)",
                    )
            # SIGTERM runs the worker's cleanup (sandbox, gateway, lab).
            _stop_worker(proc)
            if workers.cancelled:
                raise KeyboardInterrupt
            if case_timeout <= 0:
                raise RuntimeError(f"[{trial.trial_id}] trial worker did not exit")
        # Recover only if the worker was already stopped when we checked its
        # claim. It can exit between two separate liveness checks.
        worker_alive = proc.is_alive()
        if worker_state.value == WorkerState.OWNERSHIP_LOST:
            raise TrialChanged(f"[{trial.trial_id}] trial ownership changed")
        exit_code = proc.exitcode
        if (
            not timed_out
            and exit_code == 0
            and worker_state.value == WorkerState.COMPLETED
        ):
            return
        expected = claimed(attempt_claim)
        unpublished = trial_slot_record(session_dir) == {}
        try:
            if not worker_alive:
                recover_after_exit()
        except Exception as exc:
            if not workers.cancelled:
                raise
            interrupt = KeyboardInterrupt()
            report_cleanup_error(interrupt, exc)
            raise interrupt from exc
        # Termination and VM disposal can take seconds. Observe cancellations
        # received during either operation before committing to crash recovery.
        if workers.cancelled:
            raise KeyboardInterrupt
        if worker_alive or unpublished or not expected:
            record_worker_crash(
                results_root,
                session_dir,
                exit_code=exit_code,
                last_error=None,
                update_trial=False,
            )
            if worker_alive or not unpublished:
                worker_state.value = WorkerState.OWNERSHIP_LOST
                raise TrialChanged("Worker exited without a confirmed attempt")
            # Nothing it started remains, so this is an ordinary trial failure.
            attempt_claim.value = b""
            raise RuntimeError(
                f"[{trial.trial_id}] trial worker "
                + (
                    f"exceeded --case-timeout ({case_timeout}s)"
                    if timed_out
                    else f"exited with code {exit_code}"
                )
                + " before recording its trial"
            )
        verify_claim(session_dir, expected)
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
                trial_execution.finalize_timed_out_trial(
                    trial,
                    result_dir=result_dir,
                    error=error,
                    expected_claim=expected,
                    trace=trial_execution.trial_trace(
                        trial,
                        result_dir=result_dir,
                        release_meta=options["release_meta"],
                    ),
                )
        except TrialChanged:
            worker_state.value = WorkerState.OWNERSHIP_LOST
            raise
        finally:
            if worker_state.value != WorkerState.OWNERSHIP_LOST:
                verify_claim(session_dir, expected)
                token = claim.set(attempt_claim)
                try:
                    record_worker_crash(
                        results_root,
                        session_dir,
                        exit_code=exit_code,
                        last_error=logged,
                    )
                finally:
                    claim.reset(token)
        raise error
    except KeyboardInterrupt as exc:
        interruption = exc
        raise
    finally:
        try:
            finish_worker()
        except Exception as cleanup_error:
            if interruption is None:
                raise
            report_cleanup_error(interruption, cleanup_error)
