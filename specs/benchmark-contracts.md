# Benchmark release contracts

Use the benchmark engine interface to connect the current NIKA frontend with the environment, failure, tool, and scoring code selected by a benchmark release. This specification defines the four release boundaries (Contracts A through D). The [versioning policy](../VERSIONING.md) governs release compatibility and evaluation-affecting changes.

## Frontend and benchmark engine

The **frontend** owns CLI/TUI/Python orchestration, batch scheduling, agent sandboxes, budgets, provenance, and result packaging. The **benchmark engine** deploys network environments, injects failures, serves each trial's MCP gateway, validates submissions, and computes scores. The agent's model and harness are the system under test. See [Architecture](architecture.md#frontend-vs-benchmark-engine-vs-execution) for the exact package split between frontend, benchmark engine, and `nika.execution`.

A manifest with an `engine` block selects a separate engine container; a manifest without one and ad-hoc task matrices run the current NIKA engine in process. An emulation backend (Kathara or Containerlab) runs the environments inside the engine and is distinct from the benchmark engine.

```mermaid
flowchart LR
    accTitle: The four benchmark release contracts
    accDescr: The release manifest (A) tells the frontend which engine to run and the evaluation policy. The frontend drives the engine through the lifecycle protocol (B) and receives tasks, task descriptions and scores. The agent reaches the engine's MCP gateway through the agent interface (C); the frontend switches the gateway to submission, receives the submission context, passes it to the agent in structured mode, and submits the mapped answer itself in unstructured mode. Both the frontend and the engine write trial results (D).
    Manifest["A. Release manifest"] -->|Engine pin, task-file hashes,<br/>evaluation policy| Frontend["Frontend"]
    Frontend -->|B. Lifecycle requests| Engine["Benchmark engine"]
    Engine -->|Tasks, task descriptions, scores| Frontend
    Frontend -->|Task description; submission<br/>context in structured mode| Agent["Agent"]
    Agent -->|Diagnosis report| Frontend
    Agent -->|C. MCP tool calls| Gateway["Engine's MCP gateway"]
    Frontend -->|Submission phase,<br/>unstructured submit| Gateway
    Gateway -->|Submission context| Frontend
    Engine -->|Serves| Gateway
    Frontend -->|Trial run.json, agent traces,<br/>eval_metrics.json| Results["D. Trial results"]
    Engine -->|Ground truth, submission,<br/>tool calls, fault presence| Results
```

## A. Release manifest

[`RELEASE.yaml`](../benchmark/releases/0.2.0/RELEASE.yaml) declares release identity, split files and hashes, trial defaults, required images, and scoring policy. Its `engine` block selects the engine implementation and lifecycle API:

```yaml
engine:
  tag: e0d61cc7be62
  api:
    version: 1
```

Despite the field name, `engine.tag` accepts a Git tag or commit (for example `489acb5e74e4` in release `0.1.0` and `e0d61cc7be62` in release `0.2.0`). The frontend builds that reference from a clean `git archive`, so uncommitted changes cannot enter the image. `nika engine build <ref>` builds it ahead of time; otherwise the first release run builds it when no local image carries a matching commit label. Start maintenance from the pinned commit, keep pinned commits reachable, and never move a published tag. A fix that leaves the tasks, fault injection and scoring of a release unchanged may move its pin to a new commit on `release/<version>`. Push that commit first, put it first in [`PUBLISHED_COMMITS`](../src/nika/release/official.py), and keep the earlier pins there so that their runs still validate.

When reading the exact published commit from the official repository, supply the registered tag before validating the temporary manifest (since the commit cannot name itself), retain its API version, and verify declared task hashes. Other manifests must supply their own valid engine reference whenever they declare an engine.

The [official release reader](../src/nika/release/official.py) checks the requested version and all declared split hashes before sharing a downloaded release across callers. A failed read leaves the same repository, commit, and version available for retry. Concurrent readers retain usable paths for the process lifetime. Verify with [release validation and concurrency tests](../tests/leaderboard/test_official_release.py).

A manifest may also specify `engine.image`. The frontend uses that image when available locally or pullable, and otherwise builds from `engine.tag`. An image override does not check the image's commit label against the Git reference; run provenance records the image ID actually used.

The pinned engine checks, builds, and pulls its own lab images at deployment using its own Dockerfiles. The frontend checks vendor licenses and prepares the agent sandbox without touching the release's lab image tags during preflight. Because different engine commits can build different images under the same lab tag, run overlapping labs on separate Docker daemons.

Workers sharing a Docker daemon serialize each [local image build](../src/nika/net_env/utils/kathara/docker_files/docker_images.py): resolve parents first, serialize missing or stale builds by image tag across both shared-state engine containers and independent state directories of the same host user under an owner-checked host lock directory, recheck the build hash after acquiring locks, release locks on failure, and still honor explicit force rebuilds. Verify with [image build tests](../tests/nika/net_env/test_docker_images.py).

A named release selector must contain one version component matching the manifest. Explicit absolute directories and `load_release_from_dir` use the manifest version. For an in-process run selected by directory, preflight and spawned workers must read tasks from that directory. When the run records that release with a null engine image, offline grading must continue to use the in-process scorer even if a bundled version has the same name. Audits select the trusted local manifest independently of the directory and grade with its engine. Verify with the [release run](../tests/benchmark/test_trials.py) and [grading](../tests/benchmark/test_release.py) tests.

For external in-process releases that aggregate by task, save the verified `TaskList` as `local_task_list` in the run record. The [offline report](../src/nika/workflows/eval/report.py) must use the saved task order and repeats after the source directory is removed. Reject a different version, split, digest, task count or duplicate IDs. For older records, check any recorded split hash before using a same-named local release. The saved task list grants no authority to select an audit engine.

Validate release identity, scoring fields, trial defaults, and split metadata before loading tasks. Every split file must be a direct child of the release directory (no symlinks or path traversal). If a pinned release omits its count, count rows using its historical format without applying the current task schema. Atomic staging and release-freeze rules live in [Benchmark construction](benchmark-construction.md#from-a-candidate-to-a-release).

A newly frozen manifest declares `schema_version` at top level. The frontend checks it before reading tasks or selecting an engine. Manifests without it leave the format to the frontend. Before deploying trials, the frontend checks the supported engine API version and compares the manifest's task-file hashes with those reported by `describe` and `list_tasks`. A pinned engine supplies the tasks. If the selected local split differs from the official copy or cannot be read, the frontend warns about drift and marks any resulting run unofficial. The engine must still pass both hash checks. See [`catalog.py`](../src/nika/release/catalog.py) and [release plan tests](../tests/benchmark/test_release_isolation.py).

Optional `evaluation` fields constrain release runs:

| Field | Meaning | When omitted |
| --- | --- | --- |
| `access` | Diagnosis tool and node access policy | All tools and nodes allowed |
| `max_trial_sec` | Maximum permitted agent timeout | No release-specific bound |
| `submission_modes` | Allowed structured or unstructured submission modes | Both modes allowed |
| `validity.max_harness_rate` | Highest rate of each harness validity flag (`truncated_final_turn`, `infra_error`) accepted by `nika leaderboard validate` | 5% |

The frontend rejects a configured access role with a different policy, an explicit zero or above-limit timeout when `max_trial_sec` is set (`0 < timeout <= max_trial_sec`), a disallowed submission mode, or a pinned engine that lacks a requested capability (such as native Oracle on `0.1.0` or per-phase tool-call caps on `0.2.0`). Leaderboard validation reads `max_harness_rate` from the release manifest with no CLI override. The submitter chooses step, token, and time budgets within these constraints; the engine fixes tool output limits in code. Published releases do not change; corrections require a new version under [VERSIONING.md](../VERSIONING.md).

## B. Lifecycle protocol

For a verified release, agent startup and spawned workers use the same engine description as preflight, even when resume selects an image by digest. An explicit capabilities map authorizes only entries set to true. Without the map, use the described commit and then the pin rules. Discard the description on rebinding. Check [protocol negotiation](../tests/benchmark/test_protocol_negotiation.py) and [agent startup](../tests/benchmark/test_agent_session_boundary.py).

[`nika.engine_protocol`](../src/nika/engine_protocol.py) (re-exported for public stability by [`nika.benchmark_engine.protocol`](../src/nika/benchmark_engine/protocol.py)) defines `LifecycleProtocol` and its wire models. [`BenchmarkEngine`](../src/nika/benchmark_engine/engine.py) implements it in process; [`EngineClient`](../src/nika/benchmark_engine/client.py) sends authenticated HTTP requests to [`server.py`](../src/nika/benchmark_engine/server.py); frontend lifecycle resolution lives in [`workflows/benchmark/engine_lifecycle.py`](../src/nika/workflows/benchmark/engine_lifecycle.py).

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

For a release run, the frontend builds its trial grid from `list_tasks` (each task ID times trial count), resolves `--task-id` against that list, admits trials by reported resource class, and starts each trial by task ID. The engine resolves the task from its own split via [`benchmark_engine/tasks.py`](../src/nika/benchmark_engine/tasks.py), refuses unknown task IDs and ad-hoc task rows in container mode, updates its runtime session, and returns `benchmark_fingerprint` in the trial handle. `TrialRequest` accepts exactly one task source and forbids overriding failures, injection parameters, expected root causes, or healthy status on a release task ID. Published task IDs, resource classes, and deployment fingerprints are pinned in [`tests/benchmark/test_release_tasks.py`](../tests/benchmark/test_release_tasks.py).

Locally, engine and frontend share the trial directory. Over remote execution or Firecracker, the frontend and engine tolerate distinct filesystems: the engine writes `ground_truth.json`, `submission.json`, `tool_calls.jsonl`, `schedule-events.jsonl`, and engine `nika.jsonl` events on its side, and the frontend copies trial artifacts after diagnosis and teardown. `Scores` fields are fixed in API v1 while metric names and values belong to the release, so a release can add or remove metrics without bumping API v1.

When `begin` returns `scheduled: true`, the frontend opens the gateway, sends `start`, sends `agent-ready` before launching diagnosis, and polls `status` through `schedule_operation` while the engine executes injection, traffic changes, and recovery. Engines omitting `scheduled` retain immediate-start behavior; explicit scheduled tasks require an engine that supports `schedule_operation`.

The frontend records `ready: true` in trial `run.json` after `begin` succeeds, and asks the engine to score completed trials (including on resume when metrics are missing). Never fabricate metric columns when scoring fails before a usable reply. On resume, retry scoring for a finished trial with ground truth, a message trace, and either a submission or a recorded agent failure; if the scorer is unavailable or recording fails, keep the trial pending with artifacts intact and retry with the recorded scorer on the next resume. Only for an unversioned local trial whose worker died before non-submission grading (with no release in ground truth) may the built-in scorer grade from saved files. Verify with [resume tests](../tests/benchmark/test_trials.py).

The frontend passes observed infrastructure failures and `agent_error` evidence to `score`, adds token, step, tool-call counts, and validity flags from the trace, acquires the session mutation lock to confirm the closed run is unchanged with no active replacement session, stages `eval_metrics.json`, updates `score_status` and `eval_metrics` in `run.json`, and publishes `eval_metrics.json`. After teardown, a late grade or grading exception must never stop the lab again or overwrite a replacement trial. Batch runs record outcome before grading so resume can recover interrupted grades without rerunning the agent; single-case runs commit success with the grade. A worker losing ownership signals its parent, which stops the batch and excludes that slot from retries, crash records, trace sealing, and interrupt cleanup.

### Fault presence

An engine reporting `presence_checks: true` checks whether the injected configuration or state mutation still exists and appends `fault_presence_recheck` events to `nika.jsonl`. Leaderboard validation reads `before_cleanup` to flag trials whose fault disappeared early.

| Phase | When recorded |
| --- | --- |
| `post_inject` | At `agent-ready` for a static schedule (`agent_start` unset/null and every event is a failure at `0s` with no `duration` or `repeat`). In-process injections reuse injection-time verification (`check: verify_fault`); remote or Firecracker case-image labs read back the artifact (`check: recheck_artifact`); healthy tasks record `not_applicable`. |
| `during_agent` | Two seconds after `agent-ready` (skipped if `stop_trial` arrives first). |
| `before_cleanup` | At the start of `stop_trial` after `agent-ready` and before timeline recovery. `stop_trial` with status `aborted` skips this and pending checks for prompt teardown. |

Trials stopped before `agent-ready` omit `during_agent` and `before_cleanup`. For a Firecracker case-image trial, `schedule-events.jsonl` records `restored` then `verified` for lab restoration, while `nika.jsonl` records the engine's separate `post_inject` read. Non-static schedules omit `post_inject` and record per-occurrence `verified` events in `schedule-events.jsonl` ([timing and artifacts](../docs/benchmarks/scheduling.md#timing-isolation-and-artifacts)).

For an unpinned [Firecracker trial](../docs/operations/firecracker.md#case-images-optional), only an unscheduled task with one failure may use a case image. The guest captures a healthy symptom baseline before injection and transfers it to the restored session on rebind. Reserve both session IDs through protocol recovery and registration. An occupied destination must leave both sessions, their directories and the original fault binding untouched. Reject missing baselines, mismatched session owners, changes to the failure or its resolved parameters and failed symptom or artifact checks before exposing the lab to the agent. Healthy lab restores resume transient protocols and, when verification is enabled, require a fresh PingMesh scrape if configured. When IPv4 forwarding verification is enabled, compare the restored routers with the saved image and reject mismatches. Verify with the [restore tests](../tests/nika/firecracker/test_firecracker.py), [forwarding tests](../tests/nika/firecracker/test_fib.py) and [remote session tests](../tests/nika/remote/test_remote.py).

Each `fault_presence_recheck` event's `data` carries `phase`, `fault`, `result` (`present`, `absent`, `error`, or `not_applicable`), `scope`, `check`, `evidence`, and `error`. When `describe` omits `presence_checks: true`, the frontend calls `fault_check` during diagnosis and before cleanup; a check error cannot establish absence. For timed schedules, presence checks read every active fault occurrence on its injecting instance under the scheduler's mutation locks, removing planned recoveries from the active set.

### Counted agent failures

A malformed status field must not hide later valid endpoint evidence. Inspect nested exceptions without recursive traversal, ignore unusable numeric fields, and keep damaged schedule records as infrastructure errors. SDK initialization, a standalone Codex error item, and an explicitly synthetic Claude reply supply no evidence of a model turn; skip malformed trace records independently so they never hide later valid evidence, preserving endpoint-failure precedence. Verify with [`tests/benchmark/test_outcomes.py`](../tests/benchmark/test_outcomes.py).

For a batch trial failing after readiness, [`outcomes.py`](../src/nika/workflows/benchmark/outcomes.py) classifies outcomes in order:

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

With no submission, the engine records zero scores and `score_status=no_submission` when ground truth exists and there is no infrastructure evidence, or null scores and `score_status=infra_error` otherwise. Once a valid answer is submitted, infrastructure evidence leaves the grade or grading error intact. See [`score_status.py`](../src/nika/evaluator/score_status.py) and [`tests/benchmark/test_score_reply.py`](../tests/benchmark/test_score_reply.py).

### Trial states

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

On the initial reply and every poll, the client checks that the status and its optional handle name the requested session. If both sides supply an agent session ID, those IDs must also match. A mismatch raises `EngineError` before the client accepts a task or confirms teardown. Local and Remote proxies return HTTP 409 with `error_type=EngineError` for a mismatched upstream reply. Only a definitive refusal of the caller's deployment uses `FileExistsError`. The client retains the original attempt token after a mismatched stop reply so it can retry even with a legacy handle that lacks an agent ID. Verify with the [client](../tests/benchmark/test_engine_service.py) and [recovery](../tests/benchmark/test_engine_fence.py) checks.

### Container, sessions, and execution modes

The frontend starts one engine container per run, closes it when the run ends, and uses a loopback-bound HTTP service requiring the run's `NIKA-Engine-Token` header. The container mounts the host Docker socket, network namespaces, results, runtime state, cache, Containerlab working directory, and Kathara settings with the frontend user's UID/GID/username, running environments as sibling containers with `--privileged` and passwordless `sudo`. Run only trusted engine images and Git references; agent isolation relies on the separate [agent sandbox](../docs/operations/agent-sandbox.md).

Close pinned trials through the engine that deployed them, recovering the recorded image when needed, and keep the engine session record separate from the frontend trial record. An engine container's first request for a trial can be `stop_trial` (for example when cleaning up a trial from an earlier run), and an engine must serve multiple trials concurrently.

| Execution mode | In-process engine | Release with a pinned engine |
| --- | --- | --- |
| Native | Supported | Supported through an engine container |
| NIKA Remote | Supported | Engine on the lab host, sandboxed agent on the frontend |
| Firecracker | Supported | Engine in a disposable VM, sandboxed agent on the host |

### Trial records

Only confirmed engine teardown can close a running engine trial. Agent completion records `agent_end_time`. Only teardown sets `end_time`. For legacy records containing both `status: running` and an agent completion time, offline evaluation must skip discovery and reject direct loading even if no host registration exists. For an interrupted trial without local registration, require a matching launch claim and a successful engine stop or confirmed absence before marking it aborted. After a timeout, a valid submission on a previously aborted slot can be graded once the parent confirms teardown and rechecks ownership. Verify with [attempt ownership tests](../tests/benchmark/test_attempt_ownership.py).

Pass the selected engine API version into the [Oracle subprocess](../src/nika/workflows/benchmark/_oracle_worker.py) before its first request. A historical client without a version parameter can only serve v1. [Protocol negotiation tests](../tests/benchmark/test_protocol_negotiation.py) check the worker's client independently of the default.

Claim initial trial `run.json` exclusively, including failed starts. On conflict, close only the lab this worker started while preserving the existing record and sandbox; the parent suppresses crash cleanup and stops the batch when ownership is lost. A failed start whose handle has no agent session ID is checked only against the launcher nonce, so a leftover runtime record from an engine without one still lets the frontend record the error.

The frontend owns [trial records](../src/nika/workflows/benchmark/trial_record.py), writing `run.json` with engine identity under `engine`. During an engine trial, the frontend never writes the engine's session document and the engine never writes the trial's `run.json`; hands-on sessions (`nika env run`) keep writing both. The frontend copies typed reply fields to top-level `run.json` keys (`session_id`, `agent_session_id`, `session_dir`, and `benchmark_fingerprint` when returned from `TrialHandle`; `scenario_name`, `scenario_topo_size`, and `problem_names` from `TaskInfo` or the task row; `task_description` from `AgentTask`; `score_status` and `eval_metrics` from `Scores`, enriched with frontend trace counts and validity).

[`TrialHandle.environment`](../src/nika/engine_protocol.py) is an open map describing only the deployed network (lab name, backend, deployment parameters, topology/working folders, device inventory, telemetry, resource monitoring, and deployment check files), never failures, fault checks, or ground truth. The frontend stores it verbatim under `run.json["engine"]["environment"]` without editing it; older engines omitting it and failed `start_trial` records produce `"environment": {}` and still count. Engines may add or remove keys without bumping `API_VERSION` and never change the meaning of an existing key. Frontends read `environment` only for display (`nika inspect`, audits, and reports, dispatching on `engine.release_version` when needed) and for native `nika session close` fallback when the session document is missing; retry, failed-trial triage, scoring, validity flags, and leaderboard acceptance never branch on `environment`. During leaderboard packaging ([`pack.py`](../src/nika/workflows/leaderboard/pack.py)), `run.json["engine"]["environment"]` publishes only `lab_name`, `backend`, `scenario_params` (dropping host paths `topology_file` and `runtime_workdir`), and `metadata` (`topology_counts`, `machine_identities`, `telemetry`), dropping all other keys by default. Verify with [`tests/benchmark/test_trial_records.py`](../tests/benchmark/test_trial_records.py).

Reject in-process agents for pinned remote and VM runs before launch. Resume with the recorded engine image and execution mode, rejecting switches between VM and native execution or a different remote host before touching metadata or cleaning trials, and verifying the configured remote host address before sending credentials.

For [remote execution](../docs/operations/remote.md#run-a-benchmark-release), [`nika remote serve`](../src/nika/cli/commands/remote.py) binds `127.0.0.1` by default (pass `--host` to serve other machines; checked in [`tests/nika/cli/test_cli_smoke.py`](../tests/nika/cli/test_cli_smoke.py)), rejects overlapping system/state paths, and expires abandoned engines. `env/start` carries the agent session ID of the new deployment. If no answer arrives from the lab host, the client closes that deployment by its ID. The lab host removes a deployment still in progress once it finishes, and never closes a session with another ID. For [Firecracker](../docs/operations/firecracker.md#run-a-release-with-a-pinned-engine), restore a disposable VM and deploy the pinned lab inside the case timeout without restoring a current-engine case image. Remote mirrors claim their local session ID exclusively, preserve existing sessions on conflict, never remove a newer registration during post-close sync, and keep bulk remote close isolated from local-only sessions. Verify with [`tests/nika/remote/test_remote.py`](../tests/nika/remote/test_remote.py).

When an engine starts draining, the lab host must reject new engines on overlapping staging paths until it confirms container removal. This includes cleanup after the engine health check or lab image preparation fails. Daemon shutdown must drain engines already selected by the lease sweeper. Verify that a failed removal retries by container ID and that concurrent expiry and shutdown abort each trial once in [remote engine tests](../tests/nika/remote/test_remote_engines.py).

## C. Agent interface

The release engine owns the task description, MCP tools and schemas, phase rules, diagnosis access policy, tool output limits, answer format, resource and fault catalogs, and telemetry. The tool output limit belongs to each release's engine; the current engine limits tool result text to 10,000 characters outside truncation notes (see [Tool output limit](../docs/agents/mcp-servers.md#tool-output-limit)). Harness discovery, workspace schemas, proxy accounting, and submission modes live in [Agent integration](agent-integration.md).

Each trial owns its engine connection, server list, and gateway credentials, bound via [`agents/mcp_config.py`](../src/nika/agents/mcp_config.py) and tested under overlapping trials in [`tests/benchmark/test_engine_service.py`](../tests/benchmark/test_engine_service.py). A gateway forwards a POST body only when it is one UTF-8 JSON-RPC message and, for `tools/call`, has a string tool name and an arguments object; anything else gets HTTP 400 with JSON-RPC error `-32600` before it reaches a tool, because the access policy, the call budget and `tool_calls.jsonl` depend on reading it. A gateway accepts only its bound session, keeps the phase token out of agent manifests and environment variables, and restores enclosing context on close even after a failed diagnosis.

[`decide_diagnosis_access`](../src/nika/mcp/gateway/access.py) refuses container shell tools (`exec_shell`, `curl_web_test`, `iperf_test`) on native routers (`iosxr`, `routeros`) with `native_cli_required`, directing callers to `iosxr_exec` or `routeros_exec`. Host tools pass caller values as program arguments rather than shell code ([`runtime/shared/shell.py`](../src/nika/runtime/shared/shell.py): `curl_web_test` passes the URL as one argument after `--`; `iperf_test` passes `client_args` and `server_args` as quoted arguments). Router tools (`iosxr_exec`, `routeros_exec`, `srl_exec_cli`) reject newlines in `router_cli_argument` and pass one command as a single argument, and [`iosxr_exec`](../src/nika/service/lab/iosxr_api.py) rejects `run` and `bash` commands (including abbreviations and `do` prefixes) that open a Linux shell. Verify with [`tests/nika/service/mcp_gateway/test_access.py`](../tests/nika/service/mcp_gateway/test_access.py) and [`tests/nika/runtime/test_shell_history.py`](../tests/nika/runtime/test_shell_history.py).

When diagnosis returns a report, the frontend sends one phase-transition request to the trial's `gateway_url` with `X-Session-Id: <agent session ID>` and `NIKA-Phase-Token: <phase token>` and JSON body `{"phase": "submission", "diagnosis_report": "<final report>"}`. The [gateway](../src/nika/mcp/gateway/app.py) and [`mcp/submission.py`](../src/nika/mcp/submission.py) freeze the first diagnosis report exactly once (returning HTTP 403 on mismatched session or invalid phase token, and returning the original frozen report on retries), restrict access to the task server only, and return `submission_context` (`diagnosis_report`, `fault_ontology` entries with `id`, `description`, and `owner_kind` from [`failures/ownership.py`](../src/nika/failures/ownership.py), and `resources` entries with `id` and `kind`; see [Submit a diagnosis](../docs/benchmarks/root-cause-evaluation.md#submit-a-diagnosis)). Concurrent freeze requests produce one event, appended records stay separated even without a trailing LF, and mirror offsets advance only after writes succeed. All readers of `messages.jsonl` use physical LF/CRLF boundaries via [`nika.utils.trace_events`](../src/nika/utils/trace_events.py), preserving U+0085, U+2028, and U+2029 inside JSON strings. Verify with [`tests/nika/service/mcp_gateway/test_routes.py`](../tests/nika/service/mcp_gateway/test_routes.py).

In structured mode, the frontend passes `submission_context` to the submission worker, which calls `submit`. In unstructured mode, the frontend runs [`ReportMapper`](../src/nika/evaluation/report_mapper.py) (owning the mapping prompt, model client, and submission traces) and calls `submit` on the engine's task server with the chosen answer. Only the engine validates and records `{is_anomaly, root_causes}` in `submission.json`.

A trial maintains two distinct session IDs: the host `session_id` (which embeds the task ID and environment/failure names) and a fresh, opaque, path-safe, HTTP-header-safe `agent_session_id` generated via [`make_agent_session_id()`](../src/nika/utils/agent_session_id.py). The engine persists the mapping in its session store (passing the handle through the trial record for remote execution), and the frontend rejects blank or identifying handles before starting the gateway or sandbox.

```mermaid
flowchart LR
    T["Trial session ID<br/>&lt;task ID&gt;__t01__r&lt;hash&gt;<br/>(names environment and failure)"]
    A["Agent session ID<br/>20261117-130215-a-9c41e7<br/>(random)"]
    R[("Session record<br/>stores both IDs")]
    Agent[Agent]
    GW[Engine's MCP gateway]
    Lab[Environment and trial directory]
    T --> R
    A --> R
    R -- "agent session ID only" --> Agent
    Agent -- "requests carry agent session ID" --> GW
    GW -- "looks up trial session ID" --> R
    GW -- "uses trial session ID" --> Lab
```

## D. Results schema

A run records `fixed_model`, `enable_skills` and `submit_reject_limit` from the agent configuration. Resume rejects changes to these settings or the recorded task grid before modifying trial slots. When a legacy record lacks an additive identity field, the first launch that writes it records the timestamp in `identity_since` and warns that earlier trials lack this evidence. Later launches compare the saved value and preserve the timestamp. Verify legacy upgrades and setting changes with [release isolation tests](../tests/benchmark/test_release_isolation.py) and [ad hoc resume tests](../tests/benchmark/test_trials.py).

[`provenance.py`](../src/nika/release/provenance.py) defines `SCHEMA_VERSION` and builds run provenance separating frontend, engine, and host facts:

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

A declared `schema_version` must be an exact integer (rejecting booleans, strings, or unsupported integers) before resume, regrading, packing, or validation proceeds, leaving existing metrics intact on failure. On resume, `merge_run_config` in [`provenance.py`](../src/nika/release/provenance.py) preserves run ID and creation time, rejects changed run identity or schema version, validates history fields as lists of objects, and appends only distinct consecutive Git and runtime snapshots to `nika_git_history` and `provenance_history`. Once a run records a pinned engine, resume, regrading, and cleanup in [`workflows/benchmark/engine_lifecycle.py`](../src/nika/workflows/benchmark/engine_lifecycle.py) bind to its immutable recorded image ID even if the release tag later moves, failing if history lists conflicting images, the image is missing, or its commit label conflicts (allowing an unlabeled image only when explicitly selected by the local release). Verify with [`tests/benchmark/test_trials.py`](../tests/benchmark/test_trials.py), [`tests/benchmark/test_release_tasks.py`](../tests/benchmark/test_release_tasks.py), and [`tests/benchmark/test_score_reply.py`](../tests/benchmark/test_score_reply.py).

Leaderboard packaging copies `schema_version` and provenance into `results/identity.yaml`, rejecting missing or unsupported schema versions.

### Lifecycle stages

The frontend writes paired `stage_start` and `stage_end` rows to each trial's `nika.jsonl` around its engine calls so every engine (including pinned releases) reports comparable stage timings. Worker startup, frontend bookkeeping, and Firecracker VM copy release fall outside stages, so stage durations can sum to less than total elapsed time.

| Stage | Covered operation |
| --- | --- |
| `setup` | `start_trial`: lab deployment or Firecracker VM restore plus any trial-time image build |
| `prepare` | `begin`: timeline preparation (and startup injection/verification on engines such as 0.2.0 that inject during `begin`) |
| `agent` | Agent execution (and current-engine timeline injection/verification or case-image re-verification) |
| `teardown` | `stop_trial`: closing gateway, recovering mutations, and tearing down the lab |
| `grade` | `score` and publishing `eval_metrics.json` |

For injection timing on the current engine, inspect `schedule-events.jsonl` (`applied` minus `executing` elapsed seconds per `(event_index, occurrence_index)` with `operation: start`), or `inject_sec` in `cases/<key>/case.json` for Firecracker case images.

Stage rows carry `stage`, `span_id`, `trial_id`, `run_id`, and `setup_mode` (`fresh` or `restore`) in `data`; `stage_end` adds `status` (`ok`, `error`, `timeout`, or `aborted`), optional `error`, and top-level `duration_ms`. Order rows by UTC `timestamp`, not file position. Failed stages log at `WARNING` so the root error remains the last `ERROR` row. Stage rows contain no ground truth and ship with trajectories.

When a batch worker stops early, the runner closes open stages with `timeout` (before stopping on `--case-timeout`), `error` (on crash), or `aborted` (on runner stop), and adds its own `teardown` stage when it cleans up a timed-out or crashed trial (Ctrl+C cleanup is untimed).

### Inspect session lookup

The authoritative contract for Inspect session lookup, malformed-record handling, and web UI builds lives in [Leaderboard internals](leaderboard-internals.md#session-viewer).

## Contract versions

| Field | Scope | Supported value |
| --- | --- | --- |
| `engine.api.version` | Engine lifecycle API, manifest format, and engine-written files | `1` (pinned by published releases `0.1.0` and `0.2.0`) |
| `schema_version` | Frontend-written run records (`run.json`, traces, `identity.yaml`) | `1` |

Within a version, changes are strictly backward-compatible: the frontend ignores unknown reply fields, while the engine rejects unknown fields in `TrialRequest` and `GatewayRequest` so it never runs with an unrecognized option. Because releases `0.1.0` and `0.2.0` pin API v1, API v1 is frozen against incompatible changes; any breaking change requires adding a new integer version in [`nika.engine_protocol`](../src/nika/engine_protocol.py) or [`nika.release.provenance`](../src/nika/release/provenance.py) while retaining support for published engines. See [Public API versioning](architecture.md#public-python-api-stability-versioning-and-deprecation-policy) and [VERSIONING.md](../VERSIONING.md).

## Release scoring

The engine owns the rubric and returns `Scores` (`scoring_id`, `status`, named numeric metrics, and optional failure reason). The frontend verifies `scoring_id` against the release manifest and keeps host token/tool counters and trial status separate so a scorer cannot overwrite them.

Offline evaluation and recovery pass the recorded benchmark version to `score` because a fresh engine has no live trial state. Use the trial's `benchmark_version`, falling back to ground truth and then the enclosing run. Submission audits pass the resolved package version to every grade. Verify both paths with [score reply tests](../tests/benchmark/test_score_reply.py).

The manifest selects `scoring.leaderboard_primary` and `scoring.aggregation` (`trial` divides by expected trial count; `task` averages repeats within each task before averaging eligible tasks). Engines may add metrics without changing the package schema; a scored trial missing a required primary metric fails validation, and unsubmitted trials contribute zero. Changing an existing rubric or primary metric requires a new release. Verify with [`tests/leaderboard/test_e2e_release_pack.py`](../tests/leaderboard/test_e2e_release_pack.py).

### Diagnosis metrics

The [working scorer](../src/nika/evaluator/scoring.py) evaluates anomaly detection independently of predicted root causes using [canonical resource IDs](../src/nika/failures/rca/models.py) and distinct predicted `(resource_id, fault_type)` pairs. Invalid anomaly decisions score zero for detection, malformed predicted causes score zero for cause metrics, and malformed ground truth fails grading.

| Metric | Match rule |
| --- | --- |
| Joint RCA | Maximum one-to-one matching between predicted pairs and true occurrences with identical fault type; a resource matches itself, and a predicted interface also matches its node or a link containing that interface. |
| Localization | Maximum one-to-one matching between distinct predicted resources and distinct equivalence sets of true locations, ignoring fault type. |
| Fault type | Sum over fault types of `min(distinct predicted pairs, true occurrences)`. |

Normally each distinct ground-truth pair is one occurrence. For failures with `root_cause_resource_match = "any"`, alternatives group by fault type and nonempty `group_id` (or consecutive ungrouped pairs within a fault type), contributing at most one match per group while extra predictions stay in the precision denominator. Precision, recall, and F1 divide by predicted and expected counts (zero denominator yields zero, except empty predictions with explicit healthy decision and empty ground truth yield full credit), rounded to four decimal places; `rca_accuracy` and `localization_accuracy` equal their recalls.

Keep historical scoring inside pinned release engines. Task-based headlines include core and healthy tasks eligible for each objective (absent `objectives` means all three standard objectives apply), and optional vendor deltas compare matched twin and core means with fault-type-clustered confidence intervals. Verify with [`tests/nika/evaluator/test_scoring.py`](../tests/nika/evaluator/test_scoring.py), [`tests/benchmark/test_score_reply.py`](../tests/benchmark/test_score_reply.py), [`tests/nika/workflows/test_eval_report.py`](../tests/nika/workflows/test_eval_report.py), and [`tests/leaderboard/test_release_aggregation.py`](../tests/leaderboard/test_release_aggregation.py).

## Reference diagnosis

The [Oracle](../src/nika/agents/oracle/agent.py) is a trusted reference solver that uses recorded injection evidence to decide what to query through ordinary diagnosis MCP tools; ordinary harnesses never receive injection metadata or expected answers.

A pinned release runs the Oracle from the same engine image as the injector. [`workflows/benchmark/engine_lifecycle.py`](../src/nika/workflows/benchmark/engine_lifecycle.py) invokes [`workflows/benchmark/_oracle_worker.py`](../src/nika/workflows/benchmark/_oracle_worker.py) inside the running engine container by container ID, passing gateway credentials over stdin; a failed invocation ends that attempt without substituting the frontend's own plan. `--oracle` preview uses the same image.

For scheduled diagnosis, `_oracle_worker.py` signals readiness on stdout and waits for the frontend release byte on stdin after the readiness callback returns. Missing handshakes or malformed replies yield `infra_failed`, while valid pre-readiness failures are preserved. Bound exit wait after the final reply, and close pipes and reap the worker on cancellation or stall. Verify with [`tests/benchmark/test_agent_session_boundary.py`](../tests/benchmark/test_agent_session_boundary.py).

## Verify an integration

Run the [engine container E2E tests](../docs/development/testing.md#verify-benchmark-engines) to verify oracle diagnosis, ground truth, fault presence across all phases, tool calls, provenance, and owned-resource cleanup. Keep changes to task data, injection, tool behavior, and scoring separate from frontend execution changes.

### Attempt ownership during recovery

The frontend assigns a random deployment token before dispatch. Each new start gets a fresh token. Transport retries keep that token. The client binds it to the returned handle object and includes it in every operation on that handle, including readiness polls and abandonment. The v1 request models stay unchanged. A host serving a pinned engine coalesces duplicate starts and retains staging until the original start and any abort have settled. Lease expiry must recover the deployed handle even without a frontend poll.

Local containers and remote hosts fence each session ID. The current engine and both forwarding endpoints advertise attempt checks with `X-Nika-Attempt-Fenced: 1`. Cancellation retires the token even before dispatch. Recovery stops exclude concurrent starts. A recovery stop without an agent ID or token can only reach a session that the fence has not reserved. At forwarding endpoints, a retired token yields an empty stopped status for `trial_status` and `stop_trial` without a handle or task, while stale handle operations fail with a conflict; direct HEAD rejects a changed attempt with an error. A delayed operation must never act on a replacement or return its handle or task. The fence blocks teardown during handle operations and drains cancellation received during start dispatch. The local proxy closes accepted connections and joins handlers before container removal. A stopped reply from a legacy engine cannot resolve an unacknowledged start. Keep its directory reserved until ownership is established or the container exits. A confirmed deployment failure without a handle needs no teardown. The lease sweep retries incomplete drains.

The frontend passes the original handle to the gateway and presence checks. A pinned Oracle worker receives its trial token and selected API version over stdin. After teardown, a separate grading reservation accepts only the closed trial’s agent ID and directory. Reuse invalidates that reservation and waits for any grade in progress. Offline regrading and closed trials without an agent ID use an isolated scorer that hosts no deployments.

A launcher records its nonce before spawning a worker. Local registration stores the nonce atomically with the runtime owner. Before the first trial record, crash cleanup requires a matching launcher, directory and runtime generation. Unreadable evidence must retain the slot, and the scan names the directory to check and delete. Records are synced to disk before they take their final name, so a host crash leaves either the old record or the new one. Only confirmed absence permits the absent-trial path. Pinned engines store no nonce, and `0.1.0` (as well as early or incomplete records from published engines) may lack an agent session ID. For their registrations, the run's engine record, the matching directory and both slot leases prove ownership.

A worker can die before it writes `run.json`. The launcher then stops the worker's deployment by its attempt token, or closes its local registration. Once both are gone, the trial fails like any other and follows `--continue-on-error` and the retry passes. An unconfirmed stop or a foreign record aborts the batch.

Acceptance checks interrupt deployment before handle delivery, delay stop retries, preparation, readiness polls and duplicate starts across reuse, close the proxy during a partial request, and kill workers on both sides of registration and record publication. A replacement must receive no teardown, recovery or artifact writes. Unconfirmed child exit must preserve the recovery directory even if PID publication fails. Test blocked DNS resolution with more than 16 concurrent lookups and verify that excess requests start no resolver threads.
