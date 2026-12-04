"""Launch repeat trials using a spawn-safe Python entry point."""

import sys

from nika.run_config.loader import get_run_config
from nika.workflows.benchmark.load_config import load_benchmark_yaml
from nika.workflows.benchmark.run import run_benchmark_trials
from nika.workflows.benchmark.trials import task_id_for_row
from nika.utils.logger import set_console_events


def main():
    matrix, result, *requested = sys.argv[1:]
    rows = load_benchmark_yaml(matrix, include_metadata=True)
    selectors = [
        f"{task_id_for_row(row)}__t{index:02d}" for index in (2, 3) for row in rows
    ]
    if requested == ["--all-indices"]:
        selectors = []
    elif requested:
        allowed = {
            f"{task_id_for_row(row)}__t{index:02d}"
            for row in rows
            for index in (1, 2, 3)
        }
        assert set(requested) <= allowed and len(requested) == len(set(requested))
        selectors = requested
    agent = get_run_config().agent
    set_console_events(False)
    run_benchmark_trials(
        matrix,
        agent.type,
        agent.provider,
        agent.model,
        agent.max_steps,
        benchmark_rows=rows,
        n_trials=3,
        task_ids=selectors,
        batch_size=1,
        heavy_batch_size=1,
        result_dir=result,
        case_timeout=15000,
        resume=False,
        retry_passes=0,
        continue_on_error=True,
        yes=True,
        output_mode="agent",
    )


if __name__ == "__main__":
    main()
