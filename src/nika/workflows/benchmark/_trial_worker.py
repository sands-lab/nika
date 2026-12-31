"""Spawn-worker entry for a single benchmark trial.

Module-level quiet runs before ``run`` (and MCP FastMCP) is imported, so
library warnings never hit the parent TTY / Rich Live panel.
"""

from __future__ import annotations

import signal
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from nika.benchmark_engine.client import EngineClient
    from nika.run_config.schema import RunConfig

from nika.utils.warning_capture import (
    ignore_known_library_warnings,
    quiet_noisy_loggers,
)

quiet_noisy_loggers()
ignore_known_library_warnings()


def _raise_on_sigterm(signum: int, frame: Any) -> None:
    """Turn the parent's SIGTERM into ``SystemExit`` so ``finally`` blocks run.

    Cleanup (sandbox removal, MCP gateway shutdown, lab undeploy) lives in
    ``finally`` / interrupt handlers that a default SIGTERM would skip. Later
    SIGTERMs are ignored so they cannot abort that cleanup; the parent still
    SIGKILLs after its grace period.
    """
    del frame
    # A Python-level no-op (not SIG_IGN) so exec'd cleanup children keep the
    # default SIGTERM disposition.
    signal.signal(signal.SIGTERM, lambda *_: None)
    raise SystemExit(128 + signum)


def run_trial_worker(
    *,
    config: RunConfig,
    worker_state: Any,
    attempt_claim: Any = None,
    vm_generation: str | None = None,
    engine: EngineClient | None,
    releases_root: str | None = None,
    local_release: tuple[str, Path] | None = None,
    **kwargs: Any,
) -> None:
    signal.signal(signal.SIGTERM, _raise_on_sigterm)
    from nika.run_config.loader import set_run_config

    set_run_config(config)
    from nika.workflows.benchmark.attempt import (
        TrialChanged,
        WorkerState,
        claim,
        generation,
        slot_lease,
    )

    claim.set(attempt_claim)
    generation.set(vm_generation)
    from nika.benchmark_engine import benchmark_engine, use_engine
    from nika.release import catalog
    from nika.utils.logger import log_error_event
    from nika.workflows.benchmark.trial_execution import execute_trial

    if releases_root is not None:
        catalog.RELEASES_DIR = Path(releases_root)

    from nika.config import resolve_results_root
    from nika.workflows.benchmark.trials import trial_dir

    trial = kwargs["trial"]
    slot = trial_dir(
        resolve_results_root(kwargs.get("result_dir")),
        trial.case_key,
        trial.trial_index,
    )
    try:
        with (
            slot_lease(slot, worker=True),
            catalog.use_local_engine_release(local_release),
            use_engine(engine if engine is not None else benchmark_engine()),
        ):
            execute_trial(**kwargs)
            worker_state.value = WorkerState.COMPLETED
    except TrialChanged:
        # The parent must not treat a replaced trial as a crashed worker.
        worker_state.value = WorkerState.OWNERSHIP_LOST
    except Exception as error:
        log_error_event("trial_worker_error", f"{type(error).__name__}: {error}")
        raise
