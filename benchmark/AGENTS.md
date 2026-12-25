# Benchmark data

This directory holds benchmark task data. Read the [versioning policy](../VERSIONING.md) and [benchmark construction](../specs/benchmark-construction.md) before you change anything here.

## Layout

| Path | Contents | Who writes it |
| --- | --- | --- |
| `releases/<version>/` | A published benchmark release: `RELEASE.yaml` (manifest with the pinned benchmark engine), `dev.yaml`, `test.yaml` and its `README.md` | `uv run nika benchmark freeze`, once per release |
| `working/pool/` and `working/cases.yaml` | The generated candidate pool and the selected candidate tasks | `uv run nika benchmark generate` and `uv run nika benchmark select` |
| `working/validation/` | Recorded device-profile validation results | `uv run nika benchmark validate-profiles` |

## Rules

* Never edit a file under `releases/`. A correction to a published release ships as a new version. The engine pin in `RELEASE.yaml` keeps old results reproducible. Gate: the release digests in `tests/benchmark/test_release_tasks.py`.
* Never edit a file under `working/` by hand. Change the failure, scenario or generator code, then regenerate and review the diff.
* A change can alter tasks, ground truth, what the agent observes or how answers are scored. Classify such a change as an edition or a revision, even when the code change is only in the orchestrator. Only changes that preserve all of these are patches.
* Changes to compatibility, taxonomy, root-cause identity, ground truth or registries are benchmark contract changes. Follow the [nika-change-contract skill](../.agents/skills/nika-change-contract/SKILL.md).

## Check the data

```shell
uv run nika benchmark generate
uv run nika benchmark list
```

Offline checks: `tests/benchmark/test_task_files.py`, `tests/benchmark/test_candidate_catalog.py` and `tests/benchmark/test_release_tasks.py`.
