# Migrate older configurations and tasks

Use this guide after updating an existing NIKA checkout when you have saved `config/nika.yaml` files, custom task YAML files, or Python scripts written for release `0.2.0` or earlier.

Existing `0.2.0` `config/nika.yaml` files, `.env` files, CLI commands, and published `--release 0.1.0` and `--release 0.2.0` runs work without changes.

## Check your active configuration

Update your checkout and dependencies first using [Upgrade an existing install](../operations/installation.md#upgrade-an-existing-install) (for example, `git pull` followed by `./scripts/install.sh`, or `./scripts/install.sh --track stable` to follow `main`). Then validate each saved run configuration file explicitly with `--run-config` (so `NIKA_RUN_CONFIG` does not redirect the check to a different file):

```shell
uv run nika config show --run-config config/nika.yaml
```

Replace `config/nika.yaml` with the path of any other saved profile you want to check. If the file still contains deprecated keys from earlier checkouts, `nika config show` prints a warning naming each key to move or remove.

## Configuration and task YAML changes

| File | Previous key | Current key or action | Current behavior |
| --- | --- | --- | --- |
| `config/nika.yaml` | `agent.custom.base_url` | Move the value to `agent.base_url` and remove `agent.custom`. | Accepted as a fallback with a warning. |
| `config/nika.yaml` | `nika.observability`, `nika.telemetry` | Remove both keys (`model_calls.jsonl` records model calls, and telemetry subnets are fixed in code). | Ignored with a warning. |
| `config/nika.yaml` | `nika.mcp.tool_output_max_chars` | Remove the key (the benchmark engine fixes the tool output limit). | Ignored with a warning. |
| Custom task YAML (`config/tasks/*.yaml`) | `problem`, `problems` (and `problem` inside `schedule.events`) | Rename to `failure` and `failures`. | Rejected with a validation error (top-level task keys also print the rename). |

## Python API and custom failure imports

External scripts should import the top-level package exports (`from nika import RunConfig, Task, run`) described in [Run a task from Python](../benchmarks/benchmark-configuration.md#run-a-task-from-python).

Custom failure code that previously imported from `nika.problems` (including `ProblemBase`) now imports from `nika.failures` (`Failure` and `HostFailure`). See [Add an injectable failure](../development/creating-benchmark-tasks.md#add-an-injectable-failure) for the current base class and registration pattern.
