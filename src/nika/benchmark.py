"""Python entry point for authoring and running ad-hoc NIKA benchmarks."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from nika.config import bootstrap_environment, resolve_results_root
from nika.run_config.loader import get_run_config, use_run_config
from nika.run_config.schema import RunConfig
from nika.task import Task

__all__ = ["RunConfig", "Task", "run"]


def run(
    tasks: Task | Sequence[Task] | str | Path,
    *,
    config: RunConfig | None = None,
    n_trials: int = 1,
    task_ids: list[str] | None = None,
) -> Path:
    """Execute tasks or a benchmark file and return the run directory.

    Set the agent, output directory and scheduling limits in RunConfig.
    Omit task_ids to run all trials or supply a nonempty list of task or trial IDs.
    A Python call starts the selected trials without a confirmation prompt.
    """
    bootstrap_environment()
    from nika.agents.config import custom_provider_env
    from nika.workflows.benchmark.run import (
        resolve_benchmark_options,
        run_benchmark_trials,
    )

    if isinstance(n_trials, bool) or not isinstance(n_trials, int) or n_trials < 1:
        raise ValueError("n_trials must be a positive integer")
    if task_ids is not None and not task_ids:
        raise ValueError(
            "Pass at least one task ID or omit task_ids to run all trials."
        )
    cfg = config or get_run_config()
    if isinstance(tasks, (str, Path)):
        path = str(tasks)
        definitions = None
    else:
        path = None
        definitions = [tasks] if isinstance(tasks, Task) else list(tasks)
        if not definitions:
            raise ValueError("Pass at least one Task or the path to a benchmark.")
        if not all(isinstance(task, Task) for task in definitions):
            raise TypeError("Pass Task objects or the path to a benchmark.")
    with use_run_config(cfg), custom_provider_env(cfg):
        options = resolve_benchmark_options(cfg)
        root = resolve_results_root(options["result_dir"])
        options["result_dir"] = str(root)
        run_benchmark_trials(
            **options,
            benchmark_file=path,
            tasks=definitions,
            n_trials=n_trials,
            task_ids=task_ids,
            yes=True,
            output_mode="agent",
        )
        return root
