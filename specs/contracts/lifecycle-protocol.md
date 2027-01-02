---
scope:
  - src/nika/engine_protocol.py
  - src/nika/benchmark_engine/**
  - src/nika/workflows/benchmark/**
  - src/nika/remote/**
tests:
  - tests/benchmark/test_protocol_negotiation.py
  - tests/benchmark/test_fault_presence.py
  - tests/benchmark/test_outcomes.py
  - tests/benchmark/test_engine_service.py
  - tests/benchmark/test_engine_fence.py
  - tests/benchmark/test_attempt_ownership.py
  - tests/benchmark/test_release_tasks.py
  - tests/nika/remote/test_remote.py
status: implemented
---

# B. Lifecycle protocol

Part of the [benchmark release contracts](../benchmark-contracts.md). The [versioning policy](../../VERSIONING.md) governs release compatibility and evaluation-affecting changes.

<a id="B-NEGOTIATE-1"></a>
**B-NEGOTIATE-1.** For a verified release, agent startup and spawned workers use the same engine description as preflight, even when resume selects an image by digest. An explicit capabilities map authorizes only entries set to true. Without the map, use the described commit and then the pin rules. Discard the description on rebinding. Checked by: `tests/benchmark/test_protocol_negotiation.py`, `tests/benchmark/test_agent_session_boundary.py`.

[`nika.engine_protocol`](../../src/nika/engine_protocol.py) (re-exported for public stability by [`nika.benchmark_engine.protocol`](../../src/nika/benchmark_engine/protocol.py)) defines `LifecycleProtocol` and its wire models. [`BenchmarkEngine`](../../src/nika/benchmark_engine/engine.py) implements it in process; [`EngineClient`](../../src/nika/benchmark_engine/client.py) sends authenticated HTTP requests to [`server.py`](../../src/nika/benchmark_engine/server.py); frontend lifecycle resolution lives in [`workflows/benchmark/engine_lifecycle.py`](../../src/nika/workflows/benchmark/engine_lifecycle.py).

| Operation | Input | Result | Artifact and filesystem ownership |
| --- | --- | --- | --- |
| `describe` | Optional release version | API versions, release identity, engine commit, task-file hashes, host Docker/kernel versions, and `presence_checks` | Engine reads its own environment and split hashes. |
| `list_tasks` | Release version and split | Split hash and ordered task IDs, environments, topology sizes, resource classes, failure names, and labels | Engine reads its own split files after validating environments, failures, MCP servers, and split rules. |
| `start_trial` | `TrialRequest` (task ID + release + split, or ad-hoc task row), session ID, result paths | `TrialHandle` with session ID, agent session ID, trial directory, and resources | Local: shared trial directory; engine registers session. Remote/Firecracker: engine owns its remote directory; frontend mirrors local trial record. |
| `begin` | `TrialHandle` | Agent task description (`AgentTask`) and `scheduled` flag | Engine deploys/prepares timeline and writes `ground_truth.json` in its trial directory. Frontend records `ready: true` in trial `run.json`. |
| `schedule_operation` | `TrialHandle` and `start`, `agent-ready`, or `status` | Timeline state; `agent-ready` answers when the timeline releases the agent, so clients and proxies allow it as long as a deployment; it then starts engine fault-presence checks | Engine writes `schedule-events.jsonl` and `fault_presence_recheck` events in its trial directory. |
| `agent_endpoints` | `TrialHandle` and `GatewayRequest` | MCP gateway URLs, session and phase tokens, and MCP server selection | Engine serves gateway and writes `tool_calls.jsonl` and validated `submission.json` in its trial directory. |
| `close_agent_endpoints` | `TrialHandle` | Closes the trial's gateway | Engine flushes gateway logs; remote/Firecracker frontend copies trial artifacts after diagnosis. |
| `score` | `TrialHandle`, infrastructure evidence flag, and benchmark version when known | `Scores` (score status, scoring ID, metric map, failure reason) | Engine grades from `ground_truth.json`, `submission.json`, and infra flag. Frontend merges trace counts/validity and publishes `eval_metrics.json`. |
| `stop_trial` | `TrialHandle` and final session status | Records pre-cleanup fault presence, drains timeline and recovers mutations, closes lab | Engine writes final presence/cleanup events. Remote/Firecracker frontend copies final trial artifacts after teardown. |

<a id="B-TASK-1"></a>
**B-TASK-1.** For a release run, the frontend builds its trial grid from `list_tasks` (each task ID times trial count), resolves `--task-id` against that list, admits trials by reported resource class, and starts each trial by task ID. The engine resolves the task from its own split via [`benchmark_engine/tasks.py`](../../src/nika/benchmark_engine/tasks.py), refuses unknown task IDs and ad-hoc task rows in container mode, updates its runtime session, and returns `benchmark_fingerprint` in the trial handle. `TrialRequest` accepts exactly one task source and forbids overriding failures, injection parameters, expected root causes, or healthy status on a release task ID. Published task IDs, resource classes, and deployment fingerprints are pinned. Checked by: `tests/benchmark/test_release_tasks.py`.

Locally, engine and frontend share the trial directory. Over remote execution or Firecracker, the frontend and engine tolerate distinct filesystems: the engine writes `ground_truth.json`, `submission.json`, `tool_calls.jsonl`, `schedule-events.jsonl`, and engine `nika.jsonl` events on its side, and the frontend copies trial artifacts after diagnosis and teardown. `Scores` fields are fixed in API v1 while metric names and values belong to the release, so a release can add or remove metrics without bumping API v1.

When `begin` returns `scheduled: true`, the frontend opens the gateway, sends `start`, sends `agent-ready` before launching diagnosis, and polls `status` through `schedule_operation` while the engine executes injection, traffic changes, and recovery. Engines omitting `scheduled` retain immediate-start behavior; explicit scheduled tasks require an engine that supports `schedule_operation`.

<a id="B-SCORE-1"></a>
**B-SCORE-1.** The frontend records `ready: true` in trial `run.json` after `begin` succeeds, and asks the engine to score completed trials (including on resume when metrics are missing). Never fabricate metric columns when scoring fails before a usable reply. On resume, retry scoring for a finished trial with ground truth, a message trace, and either a submission or a recorded agent failure; if the scorer is unavailable or recording fails, keep the trial pending with artifacts intact and retry with the recorded scorer on the next resume. Only for an unversioned local trial whose worker died before non-submission grading (with no release in ground truth) may the built-in scorer grade from saved files. Checked by: `tests/benchmark/test_trials.py`.

The frontend passes observed infrastructure failures and `agent_error` evidence to `score`, adds token, step, tool-call counts, and validity flags from the trace, acquires the session mutation lock to confirm the closed run is unchanged with no active replacement session, stages `eval_metrics.json`, updates `score_status` and `eval_metrics` in `run.json`, and publishes `eval_metrics.json`. After teardown, a late grade or grading exception must never stop the lab again or overwrite a replacement trial. Batch runs record outcome before grading so resume can recover interrupted grades without rerunning the agent; single-case runs commit success with the grade. A worker losing ownership signals its parent, which stops the batch and excludes that slot from retries, crash records, trace sealing, and interrupt cleanup.

## Fault presence

<a id="B-PRESENCE-1"></a>
**B-PRESENCE-1.** An engine reporting `presence_checks: true` checks whether the injected configuration or state mutation still exists and appends `fault_presence_recheck` events to `nika.jsonl`. Leaderboard validation reads `before_cleanup` to flag trials whose fault disappeared early. Checked by: `tests/benchmark/test_fault_presence.py`.

| Phase | When recorded |
| --- | --- |
| `post_inject` | At `agent-ready` for a static schedule (`agent_start` unset/null and every event is a failure at `0s` with no `duration` or `repeat`). In-process injections reuse injection-time verification (`check: verify_fault`); remote or Firecracker case-image labs read back the artifact (`check: recheck_artifact`); healthy tasks record `not_applicable`. |
| `during_agent` | Two seconds after `agent-ready` (skipped if `stop_trial` arrives first). |
| `before_cleanup` | At the start of `stop_trial` after `agent-ready` and before timeline recovery. `stop_trial` with status `aborted` skips this and pending checks for prompt teardown. |

Trials stopped before `agent-ready` omit `during_agent` and `before_cleanup`. For a Firecracker case-image trial, `schedule-events.jsonl` records `restored` then `verified` for lab restoration, while `nika.jsonl` records the engine's separate `post_inject` read. Non-static schedules omit `post_inject` and record per-occurrence `verified` events in `schedule-events.jsonl` ([timing and artifacts](../../docs/benchmarks/scheduling.md#timing-isolation-and-artifacts)).

<a id="B-PRESENCE-2"></a>
**B-PRESENCE-2.** For an unpinned [Firecracker trial](../../docs/operations/firecracker.md#case-images-optional), only an unscheduled task with one failure may use a case image. The guest captures a healthy symptom baseline before injection and transfers it to the restored session on rebind. Reserve both session IDs through protocol recovery and registration. An occupied destination must leave both sessions, their directories and the original fault binding untouched. Reject missing baselines, mismatched session owners, changes to the failure or its resolved parameters and failed symptom or artifact checks before exposing the lab to the agent. Healthy lab restores resume transient protocols and, when verification is enabled, require a fresh PingMesh scrape if configured. When IPv4 forwarding verification is enabled, compare the restored routers with the saved image and reject mismatches. Checked by: `tests/nika/firecracker/test_firecracker.py`, `tests/nika/firecracker/test_fib.py`, `tests/nika/remote/test_remote.py`.

Each `fault_presence_recheck` event's `data` carries `phase`, `fault`, `result` (`present`, `absent`, `error`, or `not_applicable`), `scope`, `check`, `evidence`, and `error`. When `describe` omits `presence_checks: true`, the frontend calls `fault_check` during diagnosis and before cleanup; a check error cannot establish absence. For timed schedules, presence checks read every active fault occurrence on its injecting instance under the scheduler's mutation locks, removing planned recoveries from the active set.

## Counted agent failures

<a id="B-OUTCOME-1"></a>
**B-OUTCOME-1.** A malformed status field must not hide later valid endpoint evidence. Inspect nested exceptions without recursive traversal, ignore unusable numeric fields, and keep damaged schedule records as infrastructure errors. SDK initialization, a standalone Codex error item, and an explicitly synthetic Claude reply supply no evidence of a model turn; skip malformed trace records independently so they never hide later valid evidence, preserving endpoint-failure precedence. Checked by: `tests/benchmark/test_outcomes.py`.

<a id="B-OUTCOME-2"></a>
**B-OUTCOME-2.** For a batch trial failing after readiness, [`outcomes.py`](../../src/nika/workflows/benchmark/outcomes.py) classifies outcomes in the order below. Checked by: `tests/benchmark/test_outcomes.py`.

1. Keep `success` if the trial has a valid submission and any recorded schedule completed without error.
2. Otherwise use an engine-reported failure outcome class when present.
3. Schedule failures, trace-recorded endpoint failures, sandbox failures, and worker crashes become `endpoint_failed` or `infra_failed`.
4. Infer `agent_failed` only if none of the above apply, `nika.jsonl` records `agent_start`, `messages.jsonl` shows real agent activity (model activity, tool activity, or a frozen diagnosis), and the error matches one of:
   - The agent finished without writing a valid submission.
   - The agent CLI exited with a nonzero non-signal code (for sandboxed runners, only when the runner also reported its own exception; sandbox disconnects stay `infra_failed`).
   - The agent hit `max_steps` without an assistant report.
   - The agent produced no output or a whitespace-only report (with no model/tool activity in `messages.jsonl`, an empty report stays `infra_failed` and pending without `eval_metrics.json`; gateway logs alone do not establish a turn).
   - The agent exhausted `agent.timeout_sec` or `--case-timeout` (classified as `endpoint_failed` instead if the trace ends inside a model call and model calls account for at least 80% of wall time up to classification).
   - The model rejected the context as too long (a `max_tokens` misconfiguration where requested completion tokens alone fill the context window stays `infra_failed`).

Missing-submission and timeout causes are checked at the top-level error first; otherwise any endpoint exception in the chain yields `endpoint_failed`, and any other failure stays `endpoint_failed` or `infra_failed` (retried by `--resume`). Resume also records `agent_failed` for a finished trial with missing/unrecognized saved outcome and no valid submission if all required artifacts (including `eval_metrics.json`) exist and the trace shows agent activity; otherwise resume retries it.

<a id="B-OUTCOME-3"></a>
**B-OUTCOME-3.** With no submission, the engine records zero scores and `score_status=no_submission` when ground truth exists and there is no infrastructure evidence, or null scores and `score_status=infra_error` otherwise. Once a valid answer is submitted, infrastructure evidence leaves the grade or grading error intact. See [`score_status.py`](../../src/nika/evaluator/score_status.py). Checked by: `tests/benchmark/test_score_reply.py`.

## Trial states

Over HTTP, `start_trial`, `begin`, and `stop_trial` run asynchronously while `EngineClient` polls the HTTP-only `trial_status` endpoint and presents blocking methods to callers.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> deploying: start_trial
    deploying --> deployed
    deployed --> preparing: begin
    preparing --> ready
    ready --> stopping: stop_trial
    stopping --> stopped
    deploying --> failed
    preparing --> failed
    stopping --> failed
```

The frontend chooses `session_id` before deployment so it can query or stop a trial after a lost HTTP reply. Repeating an operation returns its current state; starting a stopped or failed trial creates a new attempt with the same ID; stopping during deployment or preparation waits for that operation before teardown. A `failed` state carries an error and outcome class (`agent_failed`, `endpoint_failed`, or `infra_failed`).

<a id="B-STATE-1"></a>
**B-STATE-1.** On the initial reply and every poll, the client checks that the status and its optional handle name the requested session. If both sides supply an agent session ID, those IDs must also match. A mismatch raises `EngineError` before the client accepts a task or confirms teardown. Local and Remote proxies return HTTP 409 with `error_type=EngineError` for a mismatched upstream reply. Only a definitive refusal of the caller's deployment uses `FileExistsError`. The client retains the original attempt token after a mismatched stop reply so it can retry even with a legacy handle that lacks an agent ID. Checked by: `tests/benchmark/test_engine_service.py`, `tests/benchmark/test_engine_fence.py`.

## Trial records

The frontend owns trial records. [Results schema](results-schema.md#trial-records) defines their fields, ownership claims and teardown rules.

## Remote and VM execution

Reject in-process agents for pinned remote and VM runs before launch. Resume with the recorded engine image and execution mode, rejecting switches between VM and native execution or a different remote host before touching metadata or cleaning trials, and verifying the configured remote host address before sending credentials.

<a id="B-REMOTE-1"></a>
**B-REMOTE-1.** For [remote execution](../../docs/operations/remote.md#run-a-benchmark-release), [`nika remote serve`](../../src/nika/cli/commands/remote.py) binds `127.0.0.1` by default (pass `--host` to serve other machines; checked in [`tests/nika/cli/test_cli_smoke.py`](../../tests/nika/cli/test_cli_smoke.py)), rejects overlapping system/state paths, and expires abandoned engines. `env/start` carries the agent session ID of the new deployment. If no answer arrives from the lab host, the client closes that deployment by its ID. The lab host removes a deployment still in progress once it finishes, and never closes a session with another ID. For [Firecracker](../../docs/operations/firecracker.md#run-a-release-with-a-pinned-engine), restore a disposable VM and deploy the pinned lab inside the case timeout without restoring a current-engine case image. Remote mirrors claim their local session ID exclusively, preserve existing sessions on conflict, never remove a newer registration during post-close sync, and keep bulk remote close isolated from local-only sessions. Checked by: `tests/nika/remote/test_remote.py`.

<a id="B-REMOTE-2"></a>
**B-REMOTE-2.** When an engine starts draining, the lab host must reject new engines on overlapping staging paths until it confirms container removal. This includes cleanup after the engine health check or lab image preparation fails. Daemon shutdown must drain engines already selected by the lease sweeper. A failed removal retries by container ID, and concurrent expiry and shutdown abort each trial once. Checked by: `tests/nika/remote/test_remote_engines.py`.

## Attempt ownership during recovery

<a id="B-ATTEMPT-1"></a>
**B-ATTEMPT-1.** The frontend assigns a random deployment token before dispatch. Each new start gets a fresh token. Transport retries keep that token. The client binds it to the returned handle object and includes it in every operation on that handle, including readiness polls and abandonment. The v1 request models stay unchanged. A host serving a pinned engine coalesces duplicate starts and retains staging until the original start and any abort have settled. Lease expiry must recover the deployed handle even without a frontend poll. Checked by: `tests/benchmark/test_engine_fence.py`.

Local containers and remote hosts fence each session ID. The current engine and both forwarding endpoints advertise attempt checks with `X-Nika-Attempt-Fenced: 1`. Cancellation retires the token even before dispatch. Recovery stops exclude concurrent starts. A recovery stop without an agent ID or token can only reach a session that the fence has not reserved. At forwarding endpoints, a retired token yields an empty stopped status for `trial_status` and `stop_trial` without a handle or task, while stale handle operations fail with a conflict; direct HEAD rejects a changed attempt with an error. A delayed operation must never act on a replacement or return its handle or task. The fence blocks teardown during handle operations and drains cancellation received during start dispatch. The local proxy closes accepted connections and joins handlers before container removal. A stopped reply from a legacy engine cannot resolve an unacknowledged start. Keep its directory reserved until ownership is established or the container exits. A confirmed deployment failure without a handle needs no teardown. The lease sweep retries incomplete drains.

The frontend passes the original handle to the gateway and presence checks. A pinned Oracle worker receives its trial token and selected API version over stdin. After teardown, a separate grading reservation accepts only the closed trial’s agent ID and directory. Reuse invalidates that reservation and waits for any grade in progress. Offline regrading and closed trials without an agent ID use an isolated scorer that hosts no deployments.

<a id="B-ATTEMPT-2"></a>
**B-ATTEMPT-2.** A launcher records its nonce before spawning a worker. Local registration stores the nonce atomically with the runtime owner. Before the first trial record, crash cleanup requires a matching launcher, directory and runtime generation. Unreadable evidence must retain the slot, and the scan names the directory to check and delete. Records are synced to disk before they take their final name, so a host crash leaves either the old record or the new one. Only confirmed absence permits the absent-trial path. Pinned engines store no nonce, and `0.1.0` (as well as early or incomplete records from published engines) may lack an agent session ID. For their registrations, the run's engine record, the matching directory and both slot leases prove ownership. Checked by: `tests/benchmark/test_interrupt_cleanup.py`, `tests/benchmark/test_attempt_ownership.py`.

A worker can die before it writes `run.json`. The launcher then stops the worker's deployment by its attempt token, or closes its local registration. Once both are gone, the trial fails like any other and follows `--continue-on-error` and the retry passes. An unconfirmed stop or a foreign record aborts the batch.

Acceptance checks interrupt deployment before handle delivery, delay stop retries, preparation, readiness polls and duplicate starts across reuse, close the proxy during a partial request, and kill workers on both sides of registration and record publication. A replacement must receive no teardown, recovery or artifact writes. Unconfirmed child exit must preserve the recovery directory even if PID publication fails. Test blocked DNS resolution with more than 16 concurrent lookups and verify that excess requests start no resolver threads.
