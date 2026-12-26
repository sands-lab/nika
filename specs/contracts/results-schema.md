---
scope:
  - src/nika/release/provenance.py
  - src/nika/workflows/benchmark/trial_record.py
  - src/nika/workflows/leaderboard/pack.py
  - src/nika/utils/trace_events.py
tests:
  - tests/benchmark/test_release_isolation.py
  - tests/benchmark/test_trials.py
  - tests/benchmark/test_trial_records.py
  - tests/benchmark/test_score_reply.py
  - tests/nika/utils/test_lifecycle.py
status: implemented
---

# D. Results schema

Part of the [benchmark release contracts](../benchmark-contracts.md). The [versioning policy](../../VERSIONING.md) governs release compatibility and evaluation-affecting changes.

<a id="D-RESULT-1"></a>
**D-RESULT-1.** A run records `fixed_model`, `enable_skills` and `submit_reject_limit` from the agent configuration. Resume rejects changes to these settings or the recorded task grid before modifying trial slots. When a legacy record lacks an additive identity field, the first launch that writes it records the timestamp in `identity_since` and warns that earlier trials lack this evidence. Later launches compare the saved value and preserve the timestamp. Checked by: `tests/benchmark/test_release_isolation.py`, `tests/benchmark/test_trials.py`.

[`provenance.py`](../../src/nika/release/provenance.py) defines `SCHEMA_VERSION` and builds run provenance separating frontend, engine, and host facts:

| File | Writer | Contents |
| --- | --- | --- |
| Run-directory `run.json` | Frontend | Configuration, budgets, `schema_version`, provenance |
| Trial-directory `run.json` | Frontend | Trial identity, readiness, outcome, score status, engine identity |
| `nika.jsonl` | Frontend, engine, and environment | Lifecycle stages, timeline events, fault-presence checks |
| `messages.jsonl`, `model_calls.jsonl` | Frontend | Agent messages and proxy model calls |
| `tool_calls.jsonl` | Engine gateway | Recorded MCP tool calls |
| `submission.json`, `ground_truth.json` | Engine | Validated answer and expected root causes |
| `eval_metrics.json` | Frontend (scores from engine `score`) | Scores, token/step/tool counters, validity flags |

Run-directory `run.json` records `schema_version: 1`, `provenance.frontend`, `provenance.engine`, and `provenance.host`. For new YAML or Python batches, it also records `task_grid_sha256` over ordered normalized rows (including expected and scheduled root causes) after profile filtering, independent of `--task-id` subsetting; resume rejects a modified grid before writing or reusing trials.

<a id="D-RESULT-2"></a>
**D-RESULT-2.** A declared `schema_version` must be an exact integer (rejecting booleans, strings, or unsupported integers) before resume, regrading, packing, or validation proceeds, leaving existing metrics intact on failure. On resume, `merge_run_config` in [`provenance.py`](../../src/nika/release/provenance.py) preserves run ID and creation time, rejects changed run identity or schema version, validates history fields as lists of objects, and appends only distinct consecutive Git and runtime snapshots to `nika_git_history` and `provenance_history`. Once a run records a pinned engine, resume, regrading, and cleanup in [`workflows/benchmark/engine_lifecycle.py`](../../src/nika/workflows/benchmark/engine_lifecycle.py) bind to its immutable recorded image ID even if the release tag later moves, failing if history lists conflicting images, the image is missing, or its commit label conflicts (allowing an unlabeled image only when explicitly selected by the local release). Checked by: `tests/benchmark/test_trials.py`, `tests/benchmark/test_release_tasks.py`, `tests/benchmark/test_score_reply.py`.

Leaderboard packaging copies `schema_version` and provenance into `results/identity.yaml`, rejecting missing or unsupported schema versions.

## Trial records

<a id="D-RECORD-1"></a>
**D-RECORD-1.** Only confirmed engine teardown can close a running engine trial. Agent completion records `agent_end_time`. Only teardown sets `end_time`. For legacy records containing both `status: running` and an agent completion time, offline evaluation must skip discovery and reject direct loading even if no host registration exists. For an interrupted trial without local registration, require a matching launch claim and a successful engine stop or confirmed absence before marking it aborted. After a timeout, a valid submission on a previously aborted slot can be graded once the parent confirms teardown and rechecks ownership. Checked by: `tests/benchmark/test_attempt_ownership.py`.

Claim initial trial `run.json` exclusively, including failed starts. On conflict, close only the lab this worker started while preserving the existing record and sandbox; the parent suppresses crash cleanup and stops the batch when ownership is lost. A failed start whose handle has no agent session ID is checked only against the launcher nonce, so a leftover runtime record from an engine without one still lets the frontend record the error.

The frontend owns [trial records](../../src/nika/workflows/benchmark/trial_record.py), writing `run.json` with engine identity under `engine`. During an engine trial, the frontend never writes the engine's session document and the engine never writes the trial's `run.json`; hands-on sessions (`nika env run`) keep writing both. The frontend copies typed reply fields to top-level `run.json` keys (`session_id`, `agent_session_id`, `session_dir`, and `benchmark_fingerprint` when returned from `TrialHandle`; `scenario_name`, `scenario_topo_size`, and `problem_names` from `TaskInfo` or the task row; `task_description` from `AgentTask`; `score_status` and `eval_metrics` from `Scores`, enriched with frontend trace counts and validity).

<a id="D-RECORD-2"></a>
**D-RECORD-2.** [`TrialHandle.environment`](../../src/nika/engine_protocol.py) is an open map describing only the deployed network (lab name, backend, deployment parameters, topology/working folders, device inventory, telemetry, resource monitoring, and deployment check files), never failures, fault checks, or ground truth. The frontend stores it verbatim under `run.json["engine"]["environment"]` without editing it; older engines omitting it and failed `start_trial` records produce `"environment": {}` and still count. Engines may add or remove keys without bumping `API_VERSION` and never change the meaning of an existing key. Frontends read `environment` only for display (`nika inspect`, audits, and reports, dispatching on `engine.release_version` when needed) and for native `nika session close` fallback when the session document is missing; retry, failed-trial triage, scoring, validity flags, and leaderboard acceptance never branch on `environment`. During leaderboard packaging ([`pack.py`](../../src/nika/workflows/leaderboard/pack.py)), `run.json["engine"]["environment"]` publishes only `lab_name`, `backend`, `scenario_params` (dropping host paths `topology_file` and `runtime_workdir`), and `metadata` (`topology_counts`, `machine_identities`, `telemetry`), dropping all other keys by default. Checked by: `tests/benchmark/test_trial_records.py`.

## Lifecycle stages

The frontend writes paired `stage_start` and `stage_end` rows to each trial's `nika.jsonl` around its engine calls so every engine (including pinned releases) reports comparable stage timings. Worker startup, frontend bookkeeping, and Firecracker VM copy release fall outside stages, so stage durations can sum to less than total elapsed time.

| Stage | Covered operation |
| --- | --- |
| `setup` | `start_trial`: lab deployment or Firecracker VM restore plus any trial-time image build |
| `prepare` | `begin`: timeline preparation (and startup injection/verification on engines such as 0.2.0 that inject during `begin`) |
| `agent` | Agent execution (and current-engine timeline injection/verification or case-image re-verification) |
| `teardown` | `stop_trial`: closing gateway, recovering mutations, and tearing down the lab |
| `grade` | `score` and publishing `eval_metrics.json` |

For injection timing on the current engine, inspect `schedule-events.jsonl` (`applied` minus `executing` elapsed seconds per `(event_index, occurrence_index)` with `operation: start`), or `inject_sec` in `cases/<key>/case.json` for Firecracker case images.

<a id="D-STAGE-1"></a>
**D-STAGE-1.** Stage rows carry `stage`, `span_id`, `trial_id`, `run_id`, and `setup_mode` (`fresh` or `restore`) in `data`; `stage_end` adds `status` (`ok`, `error`, `timeout`, or `aborted`), optional `error`, and top-level `duration_ms`. Order rows by UTC `timestamp`, not file position. Failed stages log at `WARNING` so the root error remains the last `ERROR` row. Stage rows contain no ground truth and ship with trajectories. Checked by: `tests/nika/utils/test_lifecycle.py`.

When a batch worker stops early, the runner closes open stages with `timeout` (before stopping on `--case-timeout`), `error` (on crash), or `aborted` (on runner stop), and adds its own `teardown` stage when it cleans up a timed-out or crashed trial (Ctrl+C cleanup is untimed).

## Inspect session lookup

The authoritative contract for Inspect session lookup, malformed-record handling, and web UI builds lives in [Leaderboard internals](../leaderboard-internals.md#session-viewer).
