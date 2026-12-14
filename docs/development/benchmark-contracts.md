# Benchmark release contracts

Use the benchmark engine interface to integrate the current NIKA frontend with the environment, failure, tool, and scoring code selected by a benchmark release. This reference describes the implemented interface. The [versioning policy](../../VERSIONING.md) governs release compatibility and changes to evaluation conditions.

## Frontend and benchmark engine

The **frontend** is the NIKA CLI and its agent orchestration code. The **benchmark engine** deploys the network environment, injects failures, serves the agent's MCP tools, and scores its answer. The agent's model and harness are the system under test.

| Component | Responsibilities |
| --- | --- |
| Agent | Investigate through MCP tools and produce a diagnosis |
| Frontend | Select tasks, schedule trials, launch agent sandboxes, enforce agent budgets, record provenance, evaluate validity, write trial metrics, and package results |
| Benchmark engine | Read the release's task files and compute task IDs, deploy and close environments, inject and check failures, provide task descriptions and MCP gateways, validate submissions, and compute scores |

A manifest with an `engine` block selects a separate engine container. A manifest without one uses the current NIKA's engine in process. Ad-hoc task matrices also use the in-process engine. An emulation backend, such as Kathará or Containerlab, runs the engine's environments; it is distinct from the benchmark engine.

The four contracts below connect these components:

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

[`RELEASE.yaml`](../../benchmark/releases/0.2.0/RELEASE.yaml) declares the release identity, split files and their hashes, trial defaults, required images, and scoring policy. Its `engine` block selects the implementation and lifecycle API:

```yaml
engine:
  tag: 5abbbbc3d90f
  api:
    version: 1
```

This is the engine container pin in release 0.2.0's development manifest, a commit on the `release/0.2.0` branch. A shallow or single-branch clone can lack that commit; `git fetch origin release/0.2.0` fetches it. Despite its field name, `engine.tag` accepts a Git tag or commit. The frontend builds that reference from a clean `git archive`, so uncommitted changes do not enter the image. `nika engine build <ref>` builds it ahead of a run. Without a local image whose commit label matches the reference, the first release run builds the image itself. The current frontend runs only engines that return their own trial facts; [Trial records](#trial-records) describes this requirement.

A release's engine lives on its maintenance branch, `release/<version>`. The branch starts at the commit the release first pinned and receives only the engine changes it needs to serve the current lifecycle API, so everything that defines the release stays as published. Commits on a release branch are never rewritten, so every pinned commit stays buildable. `engine.tag` names such a commit until the release is tagged; a release tag does not move once it exists.

A manifest may also provide `engine.image`. The frontend uses that image when it exists locally or can be pulled; otherwise it builds from `engine.tag`. An image override does not check the image's commit against the Git reference. Run provenance records the image ID actually used.

When the engine deploys a lab, it prepares the images that environment needs: it builds NIKA's own images from the build definitions at its commit, or reuses matching local builds, and pulls missing upstream images. An engine may also check existing image tags while it lists tasks, so a release preflight can report an image conflict before any environment starts. The frontend does not prepare a pinned release's `images.required`, because the installed NIKA's build definitions can produce different images under the same tags.

To build images that need BuildKit, such as `nika/onos` for `sdn_l3_clos`, the engine image includes Docker's buildx plugin.

Before deploying trials, the frontend checks the supported API version and compares the manifest's task-file hashes with the hashes the engine reports through `describe` and `list_tasks`. A release run takes its tasks from the engine; the frontend reads the local task files only to warn when they differ from the official release. See [`release.py`](../../src/nika/workflows/benchmark/release.py) for release validation and [`container.py`](../../src/nika/benchmark_engine/container.py) for image resolution.

Optional `evaluation` fields constrain release runs:

| Field | Meaning | When omitted |
| --- | --- | --- |
| `access` | Diagnosis tool and node access policy | All tools and nodes allowed |
| `max_trial_sec` | Maximum permitted agent timeout | No release-specific bound |
| `submission_modes` | Allowed structured or unstructured submission modes | Both modes allowed |
| `validity.max_harness_rate` | Highest rate of each harness validity flag (`truncated_final_turn`, `infra_error`) that `nika leaderboard validate` accepts | 5% |

The frontend rejects a configured access role with a different policy, a timeout above the release bound, or a disallowed submission mode. Leaderboard validation reads the harness limit from the release it checks against, so no command-line option changes it. The submitter chooses agent step, token, and time budgets within these constraints. The engine fixes tool output limits in its code; users cannot override them through run configuration.

Published releases do not change. Corrections follow the [versioning policy](../../VERSIONING.md); editing a published manifest or task file is not a way to update its behavior.

## B. Lifecycle protocol

[`LifecycleProtocol`](../../src/nika/benchmark_engine/protocol.py) defines the interface the trial loop uses for both the in-process engine and an engine container. [`BenchmarkEngine`](../../src/nika/benchmark_engine/engine.py) implements it. [`EngineClient`](../../src/nika/benchmark_engine/client.py) sends authenticated HTTP requests to the container's [service](../../src/nika/benchmark_engine/server.py).

| Operation | Input | Result |
| --- | --- | --- |
| `describe` | Optional release version | API versions, release identity, engine commit, task-file hashes, host Docker and kernel versions, and `presence_checks` when the engine records fault presence itself |
| `list_tasks` | Release version and split | The split file's hash and, in file order, each task's ID, environment, topology size, resource class, failure names, and progress label |
| `start_trial` | `TrialRequest`: task ID with release version and split, or a task row; session ID and result paths | `TrialHandle` identifying the session, trial directory, and resources, with the agent session ID, the task's fingerprint, and the deployed environment |
| `begin` | Trial handle | Agent task description after deployment and timeline preparation succeed; `scheduled` indicates that the frontend must release the timeline |
| `schedule_operation` | Trial handle and `start`, `agent-ready`, or `status` | `start` starts the engine-owned timeline. `agent-ready` returns once the agent may start and starts the engine's fault-presence checks. `status` reports progress |
| `agent_endpoints` | Trial handle and gateway request | MCP gateway URLs, session and phase tokens, and MCP server selection |
| `close_agent_endpoints` | Trial handle | Closes the trial's gateway |
| `score` | Trial handle and infrastructure evidence flag | `Scores`: score status, the release's scoring ID, its score metrics, and why grading failed. Metrics hold computed values for a scored trial, zeros for `no_submission`, and nulls for `grading_error` and `infra_error` |
| `stop_trial` | Trial handle and final session status | Records fault presence before cleanup, under the conditions in [Fault presence](#fault-presence), drains the timeline and recovers its mutations, and closes the environment |

For a release run, the frontend builds its trial grid from `list_tasks`: each task ID times the release's trial count. Before it lists the tasks, the engine checks that it can serve all of them: their environments, failures, MCP servers, and the Dev/Test split rules. It resolves `--task-id` against that list, admits trials by the resource class the engine reports, and starts each trial by task ID. The engine reads the task from its own split file, derives the failures, injection parameters, and expected root causes from it, and refuses an unknown task ID before deploying. The engine returns the task's fingerprint, `benchmark_fingerprint`, in the trial handle, and the frontend records it in the trial's `run.json`. Runs without a release, such as ad-hoc task matrices and single tasks, send the full task row to the in-process engine; an engine container refuses task rows. Published task IDs never change: [`test_release_tasks.py`](../../tests/benchmark/test_release_tasks.py) pins the task IDs, resource classes, and deployed tasks of every published release.

When the engine runs on the frontend host, the frontend and engine share trial directories. With a pinned engine on NIKA Remote or in Firecracker, the frontend copies the trial files from the lab host or VM. See [supported execution modes](#container-sessions-and-supported-execution-modes). The engine writes `ground_truth.json` as it prepares or executes the timeline, and it records the validated answer, `submission.json`, there. `score` grades the trial from those two files and the frontend's infrastructure evidence flag alone, and returns the scores in its reply. The `Scores` fields are fixed in engine API version 1; metric names and values belong to the release, so a release can add or remove a metric without a new API version. The current protocol does not transfer all results as HTTP response data.

For engines returning `scheduled: true`, the frontend opens the gateway, sends `start`, and sends `agent-ready` before it launches the agent's diagnosis. It observes completion and revisions through `schedule_operation`; the engine performs failure injection, traffic changes, and recovery on the lab controller. Engines that omit this field keep their existing immediate-start behavior. Explicit scheduled tasks require an engine that supports this operation.

The frontend records `ready: true` in the trial's `run.json` after `begin` returns, together with the task description from the reply. Failure handling and resume use that field to determine whether the agent received a valid task. The frontend asks the engine to score completed trials, including on resume when metrics are missing. It does not grade the answer itself. It sends an infrastructure failure it observed, or one recorded as the trial's `agent_error`, as the evidence flag. It then adds token, step, and tool-call counts and validity flags from the trial's traces, writes `eval_metrics.json`, and records `score_status` and `eval_metrics` in the trial's `run.json`.

### Trial records

The frontend alone writes a trial's `run.json`. The engine keeps its own record of the trial in its session document, which `nika session ps`, `nika exec`, and `nika session close` read, and its facts reach the frontend only through its replies. [Results schema](#d-results-schema) lists the writer of every other trial file.

A release's pinned engine must support this split. An engine built before it, such as `543fcae713ea`, release 0.2.0's first pin, returns no `agent_session_id` from `start_trial`. The frontend omits unset optional `TrialHandle` fields from its requests, so such an engine still accepts `begin` and `stop_trial`, but the trial fails before the agent starts because the frontend has no agent session ID to give it. Such an engine also writes the trial's `run.json` itself and overwrites fields the frontend recorded, such as `ready` and `task_description`.

Releases 0.1.0 and 0.2.0 pin engines with this split on their release branches ([Versioning](../../VERSIONING.md#releases-and-reproducibility)).

To rerun one 0.2.0 Test trial on the first pin, use a separate checkout of `543fcae713ea` on a dedicated Docker host. That checkout's manifest has no `engine` block, so it runs the engine in process. Its client sends no NIKA Remote token, so a current lab host refuses it.

1. Follow the [installation and agent setup instructions for that commit](https://github.com/sands-lab/nika/blob/543fcae713ea/README.md#prerequisites). Use the original agent, provider and model. Set `nika.execution.mode: native` and `nika.remote.enabled: false` in that checkout's `config/nika.yaml`. Run `source .venv/bin/activate` in the checkout, so `uv` is on `PATH` even when that commit's installer installed it.
2. In that checkout, run `uv run nika benchmark list --release 0.2.0 --split test` to find the original task ID. Match it to the directory under the original run's `trials/` and keep the trial suffix, such as `__t02` for the second trial. The task ID alone selects every trial of that task.
3. Replace `<task_id>__tNN` below with the full trial directory name and use a new results directory.

```shell
uv run nika benchmark run --release 0.2.0 --split test \
  --task-id '<task_id>__tNN' --result_dir results/one-trial
```

`nika session close` from the current frontend still tears down trials that such an engine created, because its stop request carries only fields that engine knows. The example below is illustrative and shows a trial that an engine with this split deployed.

The frontend copies these typed reply fields into `run.json` under the key names older records use:

| `run.json` key | Source |
| --- | --- |
| `session_id`, `agent_session_id`, `session_dir`, `benchmark_fingerprint` | `TrialHandle` |
| `scenario_name`, `scenario_topo_size`, `problem_names` | `TaskInfo`, or the task row of a run without a release |
| `task_description` | `AgentTask` |
| `score_status`, `eval_metrics` | `Scores` for the status and the scoring metrics; the frontend adds trace counts and validity flags to `eval_metrics` |

The `engine` block holds the release identity and engine commit from `describe`, the lifecycle API version the frontend used, and the `environment` map from the `start_trial` reply:

```json
{
  "session_id": "…",
  "ready": true,
  "engine": {
    "release_id": "nika-bench",
    "release_version": "<version>",
    "engine_commit": "…",
    "api_version": 1,
    "environment": {"lab_name": "…", "backend": "kathara", "scenario_params": {}, "metadata": {}}
  }
}
```

When `start_trial` fails for a batch trial, the frontend records the failure in the trial's `run.json`, and its `engine` block holds only `"environment": {}`, because there is no engine reply to copy.

`environment` describes the network the engine deployed for the trial: its lab name, emulator backend, deployment parameters, generated topology and working folders, device inventory and telemetry under `metadata`, resource monitoring, and the files of the environment's deployment checks. These rules apply to it:

* It describes only the network as built, never the failure or other ground truth.
* An engine adds or removes keys without a protocol or API version change. It never changes the meaning of an existing key; it uses a new key name instead.
* The frontend stores the value as received and never edits it.
* Frontends read it for display in `nika inspect`, audits, and reports. A missing key shows as unknown. A reader that needs per-release interpretation checks `engine.release_version`.
* When the engine's session document is missing, `nika session close` finds the trial folder through the session index, or at `<results root>/<session ID>` for a session outside a benchmark run, reads the deployment metadata from the trial's `run.json`, and uses the environment's deployment fields, such as the backend, lab name, topology file, and working folder, to tear the network down. An engine that wants this fallback returns those fields. The fallback needs a process that can read the trial's `run.json` and reach the deployed network, as in native execution. For a pinned trial on a NIKA Remote lab host, `nika session close` on the agent host finds the trial folder through the lab host's session record and tears the trial down through the engine on the lab host ([Run a benchmark release](../operations/remote.md#run-a-benchmark-release)).
* Retry, failed-trial triage, scoring, validity flags, and leaderboard acceptance never read it. If a decision needs an engine fact, that fact becomes a typed reply field through a protocol change.
* Leaderboard packaging publishes `lab_name`, `backend`, `scenario_params`, and `metadata`, and drops every other top-level key. Within `metadata` it keeps only `topology_counts`, `machine_identities`, and `telemetry`. Within `scenario_params` it drops the host paths `topology_file` and `runtime_workdir` and keeps the other keys, after the package's general redaction. A new top-level or `metadata` key is therefore not published until it is added to the allowlist, but a new `scenario_params` key is.

An engine that sends no `environment` produces `"environment": {}`, and its trials still count. Older trial records keep these keys at the top level, and readers fall back to them.

Hands-on sessions started with `nika env run` keep a single record that the session writes to both its session document and its `run.json`.

### Fault presence

An engine that reports `presence_checks: true` checks whether the configuration or state change that injected the trial's failure still exists, and appends each result to the trial's `nika.jsonl` as a `fault_presence_recheck` event. Leaderboard validation reads the `before_cleanup` result to flag trials whose fault was gone before cleanup.

| Phase | When the engine records it |
| --- | --- |
| `post_inject` | At `agent-ready`, for a static schedule: `agent_start` is unset or null and every event is a failure at offset `0s` whose `duration` and `repeat` are unset or null. A failure injected by the engine's own process is recorded with its injection-time verification (`check: verify_fault`). For a NIKA Remote lab, including a Firecracker case image, the engine reads the failure instead (`check: recheck_artifact`). When the lab host's daemon injected the failure into a freshly deployed lab, the trial's `nika.jsonl` also holds the daemon's injection-time `verify_fault` event, copied from the lab host, so the trial has two `post_inject` events; `data.check` tells them apart. A healthy task records `not_applicable` without a read |
| `during_agent` | Two seconds after `agent-ready`. If `stop_trial` arrives earlier, the engine skips this check |
| `before_cleanup` | At the start of a `stop_trial` that follows `agent-ready`, before the timeline recovers its failures. `stop_trial` with status `aborted` skips this and any pending check so an interrupted trial is torn down promptly |

A trial stopped before `agent-ready`, for example after a failed injection, has no `during_agent` or `before_cleanup` event. A case-image trial's failure was injected when its image was built. In the trial's `schedule-events.jsonl`, a `restored` record followed by `verified` shows that the lab verified the restored failure; its `post_inject` event in `nika.jsonl` is a separate read by the engine, and its `result` gives that read's outcome. A non-static schedule has no `post_inject` event, and its `schedule-events.jsonl` records each successful verification as a `verified` record ([timing, isolation, and artifacts](../benchmarks/scheduling.md#timing-isolation-and-artifacts)).

Each `fault_presence_recheck` event's `data` holds `phase`, `fault`, `result`, `scope`, `check`, `evidence`, and `error`. `result` is `present` when that change still exists, `absent`, `error` when the engine could not read the failure, or `not_applicable` when no failure is active, as in a healthy task or after a planned recovery.

`presence_checks` is optional. The frontend relies on these engine checks when `describe` returns `presence_checks: true`. If the field is missing or `false`, the engine serves a `fault_check` operation instead, and the frontend calls it during the agent run and after the agent returns. The frontend logs no `error` result from such an engine, because that result cannot distinguish a broken read from an engine that never rechecks faults. If a trial has a failure but no `before_cleanup` event, validity sets `validity_details.fault_presence` to `unverified` and adds no flag. Release 0.1.0's engine declares no `presence_checks` and its `fault_check` always returns `error`, because the release verifies a failure only at injection, so its trials have no `fault_presence_recheck` events and report `unverified`.

For a timed schedule, a presence check reads every currently active fault occurrence on its injecting instance. Planned recovery removes that occurrence from the presence requirement. With no active faults, the result is `not_applicable`; other active faults must still be present. A missing active artifact remains `absent`, and a scheduler failure remains an error. Checks hold the scheduler's mutation locks so injection and recovery cannot produce a partial observation. Agent observations of recovered faults remain valid evidence for the task's diagnosis.

### Counted agent failures

These rules apply when a batch trial fails after readiness. NIKA keeps the trial as `success` if it has a valid submission and any recorded schedule completed without errors. Otherwise, if the engine reported the failure with an outcome class, NIKA records that class, which can be `agent_failed`. Next, schedule failures, an endpoint failure recorded in the trace, sandbox failures, and trial worker exits make the trial `endpoint_failed` or `infra_failed`. NIKA infers `agent_failed` only if none of those apply, the trace shows that the agent started (an `agent_start` event plus model activity, tool activity, or a frozen diagnosis), and the error names one of these causes:

* The agent finished without writing the required submission.
* The agent CLI exited with a nonzero code that is not a signal. A nonzero exit from the sandboxed agent runner counts only when the runner also reported its own exception; a sandbox disconnect that returns a nonzero code is `infra_failed`.
* The agent reached `max_steps` without an assistant report.
* The agent produced no output or an empty report.
* The agent used up `agent.timeout_sec` or `--case-timeout`. If the trace ends inside a model call and model calls account for at least 80% of the agent's wall time, the trial is `endpoint_failed` instead. NIKA measures that time up to when it classifies the trial. After `--case-timeout`, that happens once the worker has stopped, so the open call includes the worker's cleanup time.
* The model rejected the agent's context as too long. A provider error showing that the requested completion budget alone fills the context window is a `max_tokens` misconfiguration and counts as `infra_failed`.

NIKA checks the missing-submission and timeout causes in the top-level error first. If neither matches, an endpoint exception anywhere in the error makes the trial `endpoint_failed`; otherwise NIKA looks for the other causes anywhere in its exception chain. Any other failure is `endpoint_failed` or `infra_failed`, and `--resume` retries it. See [`outcomes.py`](../../src/nika/workflows/benchmark/outcomes.py) for the exact rules.

Resume can also record `agent_failed` without one of these causes. A finished trial with a missing or unrecognized saved outcome and no valid submission becomes `agent_failed` when it already has all required artifacts, including `eval_metrics.json`, and its trace shows that the agent started. Otherwise resume retries it.

An `agent_failed` trial scores zero with `score_status=no_submission`. If the frontend recorded infrastructure evidence, `score_status=infra_error` leaves its scores null.

### Trial states

Environment startup can take minutes. Over HTTP, `start_trial`, `begin`, and `stop_trial` return a state while background work continues. `EngineClient` polls the HTTP-only `trial_status` operation and presents blocking lifecycle methods to callers.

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

The frontend chooses the session ID before deployment, so it can query or stop a trial after losing an HTTP response. Repeating an operation returns its current state. Starting a stopped or failed trial creates another attempt with the same session ID. A stop requested during deployment or preparation waits for that operation before teardown.

A `failed` state includes an error and an outcome class: `agent_failed`, `endpoint_failed`, or `infra_failed`. The frontend uses these classes for retry and resume decisions.

### Container, sessions, and supported execution modes

Native and NIKA Remote runs use one pinned engine container per run. Firecracker starts a pinned engine container in each disposable VM. In native execution the service watches the frontend process. It binds to host loopback and requires the run token on lifecycle requests. Each trial's MCP gateway has its own session token; the frontend keeps the phase token from the agent.

The host here is the machine or VM running the engine. The container shares that host's Docker daemon, network and process namespaces, and NIKA state directories. It mounts the Docker socket, network namespace directory, results, runtime state, cache, Containerlab working directory, and, when it exists, the Kathará settings file of the account that starts it. It uses that account's UID, GID, and username, the frontend user's or, on a lab host, the NIKA Remote daemon's, so host CLI commands can find the engine's sessions. Environments run as sibling containers on the host.

The engine container runs with `--privileged` and passwordless `sudo`, which give its code root-equivalent access to the host. Run engine images and Git references you trust. Agent isolation uses the separate [agent sandbox](../operations/agent-sandbox.md).

For native execution, use `nika session ps`, `nika exec`, and `nika session close` to inspect and close sessions. Cleanup of a native pinned trial restarts its recorded engine image when needed, so the engine that deployed the environment also tears it down. The engine's session documents and the trial artifacts it writes remain shared through the mounted folders; [Trial records](#trial-records) lists which side writes each file.

An engine container's first request for a trial can be `stop_trial`, for example when the frontend cleans up a trial from an earlier run. It must serve several trials concurrently.

In every execution mode, a pinned engine must return the agent session ID described in [Trial records](#trial-records).

| Execution mode | In-process engine | Release with a pinned engine |
| --- | --- | --- |
| Native | Supported | Supported through an engine container |
| NIKA Remote | Supported | Supported through an engine container on the lab host ([Run a benchmark release](../operations/remote.md#run-a-benchmark-release)) |
| Firecracker | Restores a deployed lab or case image | Starts the engine container in a disposable VM for each trial |

With NIKA Remote, the engine and the frontend do not share folders or session documents. The lab host's daemon starts the engine container there, under the daemon's account, and forwards the frontend's lifecycle requests to it. The container mounts a lab-host folder at the agent host's results path, and the frontend copies the engine's trial files from it into the agent host's trial folders. If the frontend sends no request for five minutes, the daemon aborts the run's open trials and stops the engine.

With Firecracker, the VM's daemon provides the same lifecycle interface as a NIKA Remote lab host. The frontend verifies the engine image ID, forwards the trial's MCP gateway over vsock and copies trial files back to the host. The run records `provenance.engine.firecracker: true`. Discarding the VM removes the engine's sessions. Keep the recorded engine image on the host for rescoring.

The snapshot contains the system and Docker images. The engine deploys and verifies the network for each trial.

See [Remote execution](../operations/remote.md) and [Firecracker execution](../operations/firecracker.md) for configuration.

## C. Agent interface

The agent interface consists of the task description, MCP tools and their schemas, phase rules, diagnosis access policy, tool output limits, answer format, resource and fault catalogs, and telemetry. The release's engine serves its gateway and tools, so changes to the current frontend do not replace a pinned engine's tool implementations.

During diagnosis, agents use the permitted network tools. When the agent returns its final diagnosis report, the frontend sends [one request](../../src/nika/agents/mcp_config.py) to the trial's gateway at the `gateway_url` that `agent_endpoints` returned. The phase token comes from the same reply, and the frontend keeps it from the agent, so the agent cannot reach the submission catalogs during diagnosis:

```http
POST /gateway/sessions/<agent session ID>/phase
X-Session-Id: <agent session ID>
NIKA-Phase-Token: <phase token>
Content-Type: application/json

{"phase": "submission", "diagnosis_report": "<final report>"}
```

The [gateway](../../src/nika/mcp/gateway/app.py) freezes the report, switches to submission so that only the task server is available, and returns `submission_context`: the frozen `diagnosis_report`, the `fault_ontology`, and the `resources` catalog. A request without a matching session header or a valid phase token gets HTTP 403. The task server's `submit` tool validates and records `{is_anomaly, root_causes}`.

In structured mode, the frontend passes the submission context to the agent, and the agent calls `submit`. In unstructured mode, the frontend's [`ReportMapper`](../../src/nika/evaluator/report_mapper.py) maps the report to an answer and calls `submit` itself. The mapper belongs to the frontend, not to the release: it owns the mapping prompt, the model client, and the submission traces.

The tool output limit belongs to the release, because its engine serves the gateway. The current engine limits tool result text to 10,000 characters, with truncation notes and elision markers added outside the limit. See [Tool output limit](../agents/mcp-servers.md#tool-output-limit) for the retained text and list-item rules.

For the submission, the engine gives the agent the catalog of fault types and resources it may name. See [Submit a diagnosis](../benchmarks/root-cause-evaluation.md#submit-a-diagnosis) for the schema and accepted values.

The frontend may hold task details and ground truth, for example to show progress or to package results. It must keep them from the agent: the agent gets an opaque session ID, and nothing the frontend passes to the agent names the task or its failures.

A trial therefore has two session IDs. The trial's session ID contains the task ID, which names the environment and the failure, so it stays on the host. The agent session ID is random, and it is the only one the agent sees:

```mermaid
flowchart LR
    T["Trial session ID<br/>&lt;task ID&gt;__t01__r&lt;hash&gt;<br/>(names the environment and failure)"]
    A["Agent session ID<br/>20261117-130215-a-9c41e7<br/>(random)"]
    R[("Session record<br/>stores both IDs")]
    Agent[Agent]
    GW[Engine's MCP gateway]
    Lab[Environment and trial directory]
    T --> R
    A --> R
    R -- "agent session ID only" --> Agent
    Agent -- "requests carry the agent session ID" --> GW
    GW -- "looks up the trial session ID" --> R
    GW -- "uses the trial session ID" --> Lab
```

Before a trial opens its gateway or launches an agent, the engine must store a fresh `agent_session_id` in its [`SessionStore`](../../src/nika/utils/session_store.py) record keyed by `session_id`, where its gateway looks it up, and return it in `TrialHandle.agent_session_id`. After trimming whitespace from both values, `agent_session_id` must be nonblank and differ from `session_id`. If that check fails, the frontend refuses to launch the agent and the current engine refuses to open the MCP gateway. The frontend records the returned ID in the trial's `run.json` and uses it for the sandbox name, the agent's workspace path, and the MCP `X-Session-Id` header.

Engines that manage their own session setup should generate the ID with [`make_agent_session_id()`](../../src/nika/utils/agent_session_id.py); any custom generator must produce a fresh, opaque, path-safe ID that is also a valid HTTP header value. Use the same character set as `make_agent_session_id()` for custom IDs because the phase transition uses the ID as an unescaped URL path segment. Standard session setup ([`Session.init_session()`](../../src/nika/utils/session.py)) and Firecracker restore ([`remote_rebind_session()`](../../src/nika/remote/workflows.py)) already write a fresh ID to the shared record.

Agent harnesses use MCP tools rather than direct container access. Changes to what the agent observes or how NIKA evaluates its answer must follow the [versioning policy](../../VERSIONING.md).

## D. Results schema

The results schema distinguishes the frontend that ran the agent from the engine that ran the environment. [`provenance.py`](../../src/nika/workflows/benchmark/provenance.py) defines the current schema and builds run provenance.

| File | Writer | Contents |
| --- | --- | --- |
| Run-directory `run.json` | Frontend | Configuration, budgets, schema version, provenance |
| Trial-directory `run.json` | Frontend | Trial identity, readiness, outcome, score status, and the engine's record (see [Trial records](#trial-records)) |
| `nika.jsonl` | Frontend, engine, and environment event collection | Lifecycle, timeline, and fault-presence events |
| `messages.jsonl`, `model_calls.jsonl` | Frontend | Agent messages, model calls |
| `tool_calls.jsonl` | Engine gateway | Recorded MCP calls |
| `submission.json`, `ground_truth.json` | Engine | Validated answer and injected failures |
| `eval_metrics.json` | Frontend, with scores from the engine's `score` reply | Scores, token, step, and tool-call counts, and validity flags |

Run-directory `run.json` records `schema_version: 1` and `provenance.frontend`, `provenance.engine`, and `provenance.host`. These blocks include the frontend version and commit, engine API and commit, pinned engine reference and image ID when applicable, and environment host Docker and kernel versions. For an ad-hoc batch, the engine release is null. An in-process engine has no pinned tag or image.

On resume, the frontend records changed provenance in `provenance_history`; it refuses a different schema version. Leaderboard packaging carries the schema version and provenance into `results/identity.yaml`, and validation rejects unsupported schema versions. Records written before the schema field existed use version 1.

### Lifecycle stages

To measure how long a trial spends on environment setup, injection, the agent, teardown, and scoring, read the `stage_start` and `stage_end` rows of the trial's `nika.jsonl`. The frontend writes these rows around its calls to the engine, so they cover every engine it can run, including pinned release engines. A run made with a frontend from before these rows, such as the official 0.2.0 checkout in [Trial records](#trial-records), has no stage rows. The engine's own events in the same file add finer detail. Each stage times the frontend operation in the table below, not the whole trial. Worker startup, the frontend's bookkeeping between stages, and, with Firecracker execution, releasing the VM copy after `teardown` fall outside every stage, so the stage durations can add up to less than the trial's elapsed time.

| Stage | What it covers |
| --- | --- |
| `setup` | `start_trial`: deploying the environment. Firecracker setup includes VM restore. A pinned engine starts and deploys the network inside that VM. The in-process engine attaches to the restored lab or [case image](../operations/firecracker.md#case-images-optional). Prebuilt images cost no stage time. A build retried during a trial counts toward setup |
| `prepare` | `begin`: the engine prepares the task. The current engine only prepares the fault timeline here. An engine that injects at startup, such as a release 0.2.0 engine with the [trial-record split](#trial-records), injects and verifies the fault here; the `duration_ms` of its `failure_injected` and `failure_verified` events in `nika.jsonl` times each successful injection and verification step, including in a run without stage rows; a multi-fault injection repeats one shared duration on every `failure_injected` row, so count it once |
| `agent` | The agent run, including opening and closing its agent gateway. With the current engine it also covers the fault timeline: an ordinary trial's fault is injected and verified inside this stage, and a Firecracker case-image trial's already injected fault is checked again here. For a pinned engine on NIKA Remote or in Firecracker, closing the gateway also copies the trial files from the lab host or VM |
| `teardown` | `stop_trial`: closing the trial's environment and any trial resources still open. With a pinned engine on NIKA Remote or in Firecracker, it includes the final copy of the trial files |
| `grade` | `score`: the engine scores the submission, and the frontend writes `eval_metrics.json` |

A healthy task has no fault to inject, so neither stage includes injection, and a case-image trial's fault was injected when its image was built. Stage durations cannot isolate injection. For a fault injected during the trial on the current engine, use the trial's `schedule-events.jsonl` ([timing, isolation, and artifacts](../benchmarks/scheduling.md#timing-isolation-and-artifacts)): among the records with the same `event_index` and `occurrence_index` and `operation: start`, the `elapsed` of `applied` minus that of `executing` is the time in seconds from the start of the scheduled operation, which includes the scheduler's own preparation before the fault, to its `applied` record. A later `verified` record marks the presence check. A packaged leaderboard trajectory omits `schedule-events.jsonl`; its `nika.jsonl` has the same fields under `data` on `schedule_event` rows. The earlier `dispatched` record also counts queueing. A case-image trial records `restored` instead of `applied`, because its injection happened when the image was built. That build-time injection, including its verification, is `inject_sec` (seconds) in `cases/<key>/case.json` under the Firecracker root on the host that built the image, while the image is kept; `<key>` is `data.case` of the trial's `lab_image_restore` row in `nika.jsonl`.

Both rows keep the usual `nika.jsonl` fields (`timestamp`, `level`, `event`, `message`) and put the stage fields in `data`:

| Field | Row | Meaning |
| --- | --- | --- |
| `stage` | both | One of the stages above |
| `span_id` | both | Pairs a `stage_end` with its `stage_start` |
| `trial_id`, `run_id` | both | The trial (`{task_id}__tNN`) and the benchmark run it belongs to; null for a single task run outside a batch |
| `setup_mode` | both | `fresh` outside Firecracker, `restore` for any Firecracker VM, including one in which a pinned engine deploys a new network |
| `status` | `stage_end` | How the timed operation ended: `ok`, `error`, `timeout` (an agent timeout, a Python `TimeoutError`, or `--case-timeout`), or `aborted` (Ctrl+C, or a trial worker that was stopped). It is not the trial's result: read `outcome` and `score_status` in the trial's `run.json` for that |
| `error` | `stage_end` | Diagnostic text for a failed stage, such as the exception or the case timeout; may be absent |
| `duration_ms` | `stage_end`, top level | Stage wall-clock time in milliseconds |

Timestamps use the same UTC clock as `messages.jsonl`, so agent steps can be placed inside the `agent` stage. Stages run one after another and do not overlap. Order rows by `timestamp`, not by position in the file: a single task run outside a batch writes its `setup` rows when `start_trial` returns, so a run whose `start_trial` fails has no stage rows. A failed stage ends at `WARNING` level, so the failure's own `ERROR` row stays the last error in the file. The rows are frontend facts and contain no ground truth. Like the rest of `nika.jsonl`, they are published with leaderboard trajectories.

When a batch trial worker stops early, the batch runner ends the stages it left open:

* **`--case-timeout`:** the runner ends the running stage with `timeout` before it stops the worker. The worker's cleanup inside the interrupted call, before its own `teardown` stage starts, is not in any stage.
* **Crash or forced stop:** a stage still open after the worker exits ends with `error`, or with `aborted` if the runner stopped the worker.
* **Runner cleanup:** when the runner then closes a timed-out or crashed trial itself, it adds its own `teardown` stage, which can be the trial's first or a short second one. The runner's Ctrl+C cleanup is not timed. Adding up the `teardown` stages present gives the recorded teardown time; a missing `teardown` stage does not mean that no cleanup ran.

## Contract versions

Two interface versions serve different readers:

| Field | Covers | Current supported value |
| --- | --- | --- |
| `engine.api.version` in the release manifest | Engine lifecycle API, manifest interpretation, and engine-written results | `1` |
| `schema_version` in run-directory `run.json` | Frontend-written run records | `1` |

Backward-compatible additions retain the interface version. The frontend ignores reply fields it does not know, so an engine can add reply fields within a version. The engine refuses fields it does not know in a trial request (`TrialRequest`) or a gateway request (`GatewayRequest`), so it never runs a trial or opens a gateway without a setting the frontend asked for. A breaking change requires another supported version. Engine API version 1 may still change incompatibly until a release tag pins an engine that serves it. The frontend rejects unsupported versions before running a release or reading its results. These interface versions do not replace the benchmark version or determine whether a change needs an edition, revision, or patch; use the [versioning policy](../../VERSIONING.md) for that decision.

## Verify an integration

For Firecracker, [run one trial with a sandboxed agent](../operations/firecracker.md#run-a-release-with-a-pinned-engine). The [engine container E2E tests](testing.md#verify-benchmark-engines) use the host's oracle or mock agent. Use a working Docker daemon and set `nika.execution.mode: native` and `nika.remote.enabled: false` in `config/nika.yaml`. By default the command below tests an engine built from the current commit. Check the skip summary to confirm that the trials ran.

```shell
uv run pytest tests/benchmark/test_engine_container_e2e.py -q -ra
```

Running them against a release manifest's pinned engine (`NIKA_CI_ENGINE_PINNED=1`) requires a pin with the [trial-record split](#trial-records), which the pins of releases 0.1.0 and 0.2.0 have. They check each lifecycle stage, ground truth, fault presence as the engine's `presence_checks` declares it, tool calls, provenance, and removal of owned runtime resources. An oracle run also checks the diagnosis; a mock run submits the expected answer, so it checks only submission and scoring. The manual release verification workflow runs every task of a release that this checkout can also run in process, such as 0.2.0, and compares pinned-engine scores with the in-process engine. For 0.1.0, use the all-task command in [Verify benchmark engines](testing.md#verify-benchmark-engines). Keep changes to task data, injection, tool behavior, and scoring separate from frontend execution changes so reviewers can assess their effect on benchmark reproducibility.
