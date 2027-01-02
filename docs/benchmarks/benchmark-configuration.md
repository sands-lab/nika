# Choose and run a benchmark

Use a published release to compare agents on the same tasks and scoring rules. To try a new environment, fault or schedule, use a [task file](scheduling.md#organize-task-files), [Python](#run-a-task-from-python) or the [working matrix](#working-matrix).

## Run a published task

[Configure your agent](../agents/agent-implementations.md) and start Docker locally. Published releases use their own benchmark engines, built from a commit on the release branch (fetched automatically from `origin` when missing, or manually with `git fetch origin release/0.3.0`). The first run may build or download images. To check the default release in advance, run `uv run nika benchmark releases`.

List the available releases and choose a task from a split.

```shell
uv run nika benchmark list
uv run nika benchmark list --release 0.3.0 --split test
```

Replace `TASK_ID` with a listed ID. This runs all repetitions of one task. Append `__t01` to the ID to run just the first trial.

```shell
uv run nika benchmark run --release 0.3.0 --split test --task-id TASK_ID --result_dir results/try-one
```

To run every mandatory Test task, omit `--task-id`. [Optional vendor-twin tasks](#optional-vendor-twin-tasks) run only when you select them. Use a separate results directory for each agent and configuration. Check the trial count and model cost before confirming.

```shell
uv run nika benchmark run --release 0.3.0 --split test --result_dir results/my-run
uv run nika eval summary --result_dir results/my-run
```

[Inspect individual trials](../operations/session-inspect.md), [interpret the scores](root-cause-evaluation.md) or [package a leaderboard submission](leaderboard-submission.md).

## Release runs and retries

To continue an interrupted run, repeat the original command with `--resume` and the same `--result_dir`. NIKA skips counted trials, retries infrastructure and endpoint failures, and recovers missing grades when it can. A trial marked `no_submission` counts as zero and is skipped on resume. See [when a trial counts](evaluation-pipeline.md#when-a-trial-counts) for which failures count against the agent and which are retried.

For a pinned release, use native Docker, a [remote lab host](../operations/remote.md#run-a-benchmark-release) or a [Firecracker VM](../operations/firecracker.md#run-a-release-with-a-pinned-engine). Use a sandboxed agent for remote or VM execution. Passing a bundled split with `--config` also selects its release engine.

### Optional vendor-twin tasks

A [vendor twin](../../GLOSSARY.md#benchmarks) repeats a task on another router platform. Releases with twins skip them by default. To add a platform, finish the mandatory trials and [prepare its images](../operations/multi-vendor-routers.md#prepare-the-host-and-the-vendor-image).

Select rows with `slice: vendor_twin` and the desired `router_platform` in the release's `test.yaml`. Find their IDs in the same order in `uv run nika benchmark list --release VERSION --split test --json`. Repeat `--task-id` for [every twin of that platform](leaderboard-submission.md#before-you-start).

```shell
uv run nika benchmark run --release VERSION --split test --result_dir results/my-run --resume \
  --task-id FIRST_TWIN_ID --task-id SECOND_TWIN_ID
```

## Run a task from Python

Save this example as `healthy.py` in a NIKA checkout and run `uv run python healthy.py`. It starts a small network with the development-only mock agent. The same host prerequisites apply as for the CLI.

```python
from nika import RunConfig, Task, run

if __name__ == "__main__":
    task = Task(scenario="dc_clos", topo_size="s", failure="healthy")
    config = RunConfig.model_validate({
        "agent": {"type": "mock", "model": "mock-v1"},
        "nika": {"result_dir": "results/healthy-check"},
    })
    print(run(task, config=config))
```

`run` starts without confirmation and returns the results directory. Keep the main guard so workers can start safely.

| Argument | What to pass |
| --- | --- |
| `tasks` | A `Task`, a nonempty sequence of tasks or a local task file or directory. For a [published split](#run-a-published-task), use the CLI so the release engine runs it. |
| `config` | A `RunConfig`. Omit it to use the active [configuration](../operations/configuration.md). |
| `n_trials` | A positive integer giving the repetitions per task. The default is one. |
| `task_ids` | A nonempty list of task IDs such as `[task.task_id]` or trial IDs such as `[f"{task.task_id}__t01"]`. Omit it to select all trials. |

For a single attempt that returns a reward, use the [rollout API](../development/rollout-clients.md).

## Working matrix

Preview the selected tasks before running them with the installed NIKA version.

```shell
uv run nika benchmark list --config benchmark/working/cases.yaml
uv run nika benchmark run --config benchmark/working/cases.yaml
```

The full [candidate pool](../../benchmark/working/pool/) includes variants that require licensed images. Pass `--config benchmark/working/pool --skip-licensed` to exclude those variants, or select a platform with `--device-profile`. The [coverage matrix](../../specs/generated/coverage-matrix.md) shows which failures each environment supports.

### Prepare Dev and Test splits

For a new release, [generate candidates](../development/creating-benchmark-tasks.md#add-benchmark-tasks), prepare separate `dev.yaml` and `test.yaml` files under the [split rules](../../specs/benchmark-construction.md#dev-and-test-splits), then [validate and freeze them](release-admission.md). Published task files stay unchanged.
