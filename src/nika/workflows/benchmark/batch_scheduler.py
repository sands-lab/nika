"""Sliding-window batch scheduling, admission control, and trace sealing."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from contextvars import copy_context
from functools import partial
from types import SimpleNamespace
from typing import Any, Unpack

from nika.config import resolve_results_root
from nika.firecracker import firecracker_enabled
from nika.firecracker.schedule import group_by_variant, hugepage_pool_mib
from nika.run_config.loader import get_run_config
from nika.utils.session_artifacts import seal_traces
from nika.workflows.benchmark import worker_pool
from nika.workflows.benchmark.admit import TrialQueue
from nika.workflows.benchmark.attempt import (
    TrialChanged,
    claim,
    claimed,
    cleanup_claims,
    slot_lease,
    verify_claim,
)
from nika.workflows.benchmark.display import BenchmarkProgress, read_trial_metrics
from nika.workflows.benchmark.endpoint import (
    EndpointBackoff,
    EndpointUnavailable,
    probe_model,
)
from nika.workflows.benchmark.trial_execution import WorkerOptions
from nika.workflows.benchmark.trials import (
    Trial,
    counted_trial_record,
    trial_complete,
    trial_dir,
    trial_outcome,
)


def make_endpoint_guard(options: WorkerOptions) -> EndpointBackoff:
    return EndpointBackoff(
        get_run_config().benchmark,
        lambda timeout: probe_model(
            options["llm_provider"],
            options["model"],
            timeout,
            agent_type=options["agent_type"],
        ),
    )


def run_trials_batch(
    trials_batch: list[Trial],
    *,
    continue_on_error: bool,
    case_timeout: int,
    max_workers: int | None = None,
    heavy_batch_size: int = 1,
    verbose: bool = False,
    progress: BenchmarkProgress | None = None,
    on_trial_finished: Callable[[bool], None] | None = None,
    endpoint_guard: EndpointBackoff | None = None,
    **options: Unpack[WorkerOptions],
) -> list[str]:
    """Refill available slots after each completion and account for each result once."""
    failures: list[str] = []
    if not trials_batch:
        return failures
    use_vm = firecracker_enabled()
    if use_vm:
        trials_batch = group_by_variant(trials_batch)
    light_limit = max(1, int(max_workers or len(trials_batch)))
    workers = min(max(light_limit, int(heavy_batch_size)), len(trials_batch))
    # Parallel Kathara/MCP work is not safe on shared in-process clients.
    batch = worker_pool.TrialWorkers()
    launch: Callable[[Trial], Any] = partial(
        worker_pool.run_trial_with_timeout,
        progress=progress,
        case_timeout=case_timeout,
        workers=batch,
        **options,
        isolate=workers > 1,
        verbose=verbose,
    )
    guard = endpoint_guard or make_endpoint_guard(options)
    result_dir = options["result_dir"]
    results_root = resolve_results_root(result_dir)

    def _run_one(trial: Trial) -> None:
        slot = trial_dir(results_root, trial.case_key, trial.trial_index)
        local = SimpleNamespace(value=b"")
        batch.claims[trial.trial_id] = local
        token = claim.set(local)
        try:
            with slot_lease(slot):
                _launch(trial)
        except BlockingIOError as exc:
            raise TrialChanged("Trial launcher is active") from exc
        finally:
            claim.reset(token)
            if event := batch.launchers.get(trial.trial_id):
                event.set()

    def _launch(trial: Trial) -> None:
        with batch.lock:
            if batch.cancelled:
                raise KeyboardInterrupt
            batch.started[trial.trial_id] = None
        session_dir = trial_dir(results_root, trial.case_key, trial.trial_index)
        if progress is not None:
            progress.start_trial(trial.trial_id, trial.label, session_dir)
        elif verbose:
            if workers == 1 and case_timeout <= 0:
                print(f"{trial.label} {trial.trial_id} running")
            else:
                print(f"[batch] start {trial.label} {trial.trial_id}")

        try:
            launch(trial)
        except TrialChanged:
            with batch.lock:
                batch.started.pop(trial.trial_id, None)
                batch.claims.pop(trial.trial_id, None)
            raise
        except KeyboardInterrupt:
            # Serial trials have no child launcher to mark cancellation.
            # Preserve their claim for cleanup if the first stop failed.
            with batch.lock:
                batch.cancelled = True
            raise
        finally:
            expected = claimed(batch.claims.get(trial.trial_id))
            if expected and not batch.cancelled:
                verify_claim(session_dir, expected)
                seal_traces(session_dir, expected=expected)

    def _on_finished(trial: Trial, *, failed: bool = False) -> None:
        session_dir = trial_dir(results_root, trial.case_key, trial.trial_index)
        # Repair an interrupted grade before counting the trial. Incomplete
        # slots stay retryable and must not advance the progress counter.
        expected = claimed(batch.claims.get(trial.trial_id))
        if expected:
            verify_claim(session_dir, expected)
        record = counted_trial_record(session_dir, heal=progress is not None)
        outcome = record["outcome"] if record else trial_outcome(session_dir)
        complete = trial_complete(record)
        if progress is not None:
            if complete:
                progress.finish_trial(
                    trial.trial_id,
                    metrics=read_trial_metrics(session_dir),
                    failed=failed or outcome == "agent_failed",
                )
            else:
                progress.abandon_trial(trial.trial_id)
        guard.record(outcome)
        if on_trial_finished is not None:
            on_trial_finished(complete)

    def _collect(trial: Trial, result: Callable[[], None]) -> None:
        # Only trial failures go through retry accounting. A callback failure
        # must propagate without notifying the endpoint guard a second time.
        try:
            result()
        except TrialChanged:
            # Never seal, repair, or retry another run's slot.
            raise
        except Exception as error:
            _on_finished(trial, failed=True)
            if not continue_on_error:
                raise
            message = f"[{trial.trial_id}] {error}"
            log = progress.log if progress is not None else print
            log(f"TRIAL FAILED (continuing): {message}")
            failures.append(message)
        else:
            _on_finished(trial)
        batch.collected(trial.trial_id)

    pool = None
    try:
        if workers == 1:
            for trial in trials_batch:
                guard.wait()
                _collect(trial, partial(_run_one, trial))
            return failures

        pending = TrialQueue(
            trials_batch, batch_size=light_limit, heavy_batch_size=heavy_batch_size
        )
        if verbose and progress is None:
            print(
                f"[batch] running {len(trials_batch)} trial(s) "
                f"(max {pending.light_limit} light / {pending.heavy_limit} heavy concurrent)"
            )

        free_mib = hugepage_pool_mib() if use_vm else None
        futures: dict[Future[None], tuple[Trial, int]] = {}
        pool = ThreadPoolExecutor(max_workers=workers)
        while pending or futures:
            if pending and guard.paused and not futures:
                guard.wait()
            while pending and len(futures) < workers and not guard.paused:
                admission = pending.admit(len(futures), free_mib=free_mib)
                if admission is None:
                    break
                trial, need = admission
                future = pool.submit(copy_context().run, _run_one, trial)
                futures[future] = admission
                if free_mib is not None:
                    free_mib -= need

            # Only endpoint backoff can expire without a completion. Slots
            # and huge-page reservations change when a worker finishes.
            finished, _ = wait_futures(
                futures,
                timeout=0.2 if guard.paused else None,
                return_when=FIRST_COMPLETED,
            )
            for future in finished:
                trial, need = futures.pop(future)
                if free_mib is not None:
                    free_mib += need
                _collect(trial, future.result)
            if futures or pending:
                guard.poll()
    except BaseException as error:
        interrupted = isinstance(error, (KeyboardInterrupt, EndpointUnavailable))
        if interrupted:
            print(
                f"\nRun aborted. Cleaning up running benchmark sessions under {results_root}…"
            )
        if interrupted or pool is not None:
            batch.stop(signal_first=not isinstance(error, KeyboardInterrupt))
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)
            with batch.lock:
                draining = list(batch.launchers.values())
            for event in draining:
                event.wait()
            slots = batch.cleanup_slots()
            token = cleanup_claims.set(
                {slot: claimed(batch.claims.get(slot)) for slot in slots}
            )
            try:
                worker_pool.cleanup_benchmark_interrupt(results_root, trial_ids=slots)
            finally:
                cleanup_claims.reset(token)
        raise
    finally:
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
    return failures
