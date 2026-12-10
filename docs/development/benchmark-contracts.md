# Benchmark release contracts

Use the benchmark engine interface to integrate the current NIKA frontend with the environment, failure, tool, and scoring code selected by a benchmark release. This reference describes the implemented interface. The [versioning policy](../../VERSIONING.md) governs release compatibility and changes to evaluation conditions.

## Frontend and benchmark engine

The **frontend** is the NIKA CLI and its agent orchestration code. The **benchmark engine** deploys the network environment, injects failures, serves the agent's MCP tools, and scores its answer. The agent's model and harness are the system under test.

| Component | Responsibilities |
| --- | --- |
| Agent | Investigate through MCP tools and produce a diagnosis |
| Frontend | Select tasks, schedule trials, launch agent sandboxes, enforce agent budgets, record provenance, evaluate validity, write trial metrics, and package results |
| Benchmark engine | Read the release's task files and compute task IDs, deploy and close environments, inject and check failures, provide task descriptions and MCP gateways, validate submissions, and compute scores |

The frontend also maps unstructured diagnosis reports through [`ReportMapper`](../../src/nika/evaluator/report_mapper.py), which owns the mapping prompt, the model client, and the submission traces. The engine's task tool validates and records the resulting answer. Moving the mapper into the release's engine remains follow-up work under [#292](https://github.com/sands-lab/nika/issues/292).

A manifest with an `engine` block selects a separate engine container. A manifest without one uses the current NIKA's engine in process. Ad-hoc task matrices also use the in-process engine. An emulation backend, such as Kathará or Containerlab, runs the engine's environments; it is distinct from the benchmark engine.

## A. Release manifest

[`RELEASE.yaml`](../../benchmark/releases/0.2.0/RELEASE.yaml) declares the release identity, split files and their hashes, trial defaults, required images, and scoring policy. Its `engine` block selects the implementation and lifecycle API:

```yaml
engine:
  tag: 543fcae713ea
  api:
    version: 1
```

This is the engine reference in release 0.2.0's manifest, a commit on the `release/0.2.0` branch. Despite its field name, `engine.tag` accepts a Git tag or commit. The frontend builds that reference from a clean `git archive`, so uncommitted changes do not enter the image. `nika engine build <ref>` builds it ahead of a run. Without a local image whose commit label matches the reference, the first release run builds the image itself.

A release's engine lives on its maintenance branch, `release/<version>`. The branch starts at the commit the release first pinned and receives only the engine changes it needs to serve the current lifecycle API, so everything that defines the release stays as published. Commits on a release branch are never rewritten, so every pinned commit stays buildable. `engine.tag` names such a commit until the release is tagged; a release tag does not move once it exists.

A manifest may also provide `engine.image`. The frontend uses that image when it exists locally or can be pulled; otherwise it builds from `engine.tag`. An image override does not check the image's commit against the Git reference. Run provenance records the image ID actually used.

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

### Find vendor-twin task IDs

Use the release inventory to find all vendor-twin tasks for one platform. The `nika benchmark list --json` output omits `slice` and `router_platform`, which are needed to select the full set. For pinned releases, read the inventory from the benchmark engine. For unpinned releases, derive the IDs from the task rows in the selected split.

Set `VERSION`, `SPLIT`, and `ROUTER_PLATFORM` (for example, `sonic`) and set `TWIN_TASK_FILE` to a new output file. Run the snippet from the repository root. It writes one task ID per line to the file and leaves engine build output in the terminal. It exits with an error if the split has no twins for that platform.

```shell
uv run python - "${VERSION:?}" "${SPLIT:?}" "${ROUTER_PLATFORM:?}" "${TWIN_TASK_FILE:?}" <<'PY'
import sys
from pathlib import Path

from nika.workflows.benchmark.release import load_release, pinned_release_tasks
from nika.workflows.benchmark.trials import task_id_for_row

version, split, platform, output_path = sys.argv[1:]
release = load_release(version, split=split, read_tasks=None)
if release.manifest.get("engine") is not None:
    ids = [
        task.task_id
        for task in pinned_release_tasks(release).tasks
        if task.slice == "vendor_twin" and task.router_platform == platform
    ]
else:
    ids = [
        task_id_for_row(row)
        for row in release.cases
        if row.get("slice") == "vendor_twin" and row.get("router_platform") == platform
    ]

if not ids:
    raise SystemExit(f"No vendor-twin tasks for {platform} in {version} {split}")
with Path(output_path).open("x", encoding="utf-8") as output:
    print(*ids, sep="\n", file=output)
PY
```

In Bash, save the original benchmark command as an array named `mandatory_run` by wrapping it in `mandatory_run=(...)`. Keep its original run configuration and overrides, export any original environment variable assignments separately, and remove any task selectors or `--no-resume` flag. Pass the full list of IDs to the same command as follows.

```bash
if ! mapfile -t twin_ids < "${TWIN_TASK_FILE:?}" || (( ${#twin_ids[@]} == 0 )); then
  echo "Could not read any vendor-twin task IDs" >&2
  exit 1
fi

twin_args=()
for task_id in "${twin_ids[@]}"; do
  twin_args+=(--task-id "$task_id")
done

: "${mandatory_run[0]:?save the original benchmark command in the mandatory_run array}"
"${mandatory_run[@]}" --resume "${twin_args[@]}"
```

## B. Lifecycle protocol

[`LifecycleProtocol`](../../src/nika/benchmark_engine/protocol.py) defines the interface the trial loop uses for both the in-process engine and an engine container. [`BenchmarkEngine`](../../src/nika/benchmark_engine/engine.py) implements it. [`EngineClient`](../../src/nika/benchmark_engine/client.py) sends authenticated HTTP requests to the container's [service](../../src/nika/benchmark_engine/server.py).

| Operation | Input | Result |
| --- | --- | --- |
| `describe` | Optional release version | API versions, release identity, engine commit, task-file hashes, host Docker and kernel versions |
| `list_tasks` | Release version and split | The split file's hash and, in file order, each task's ID, environment, topology size, resource class, failure names, and progress label |
| `start_trial` | `TrialRequest`: task ID with release version and split, or a task row; session ID and result paths | `TrialHandle` identifying the session, trial directory, and resources |
| `begin` | Trial handle | Agent task description after deployment and timeline preparation succeed; `scheduled` indicates that the frontend must release the timeline |
| `schedule_operation` | Trial handle and `start`, `agent-ready`, `status`, or `close` | Starts or observes the engine-owned timeline, or drains its work and recovers its mutations |
| `agent_endpoints` | Trial handle and gateway request | MCP gateway URLs, session and phase tokens, and MCP server selection |
| `close_agent_endpoints` | Trial handle | Closes the trial's gateway |
| `fault_check` | Trial handle | Failure-presence result or check error |
| `score` | Trial handle and infrastructure evidence flag | `Scores`: score status, the release's scoring ID, its score metrics, and why grading failed. Metrics hold computed values for a scored trial, zeros for `no_submission`, and nulls for `grading_error` and `infra_error` |
| `stop_trial` | Trial handle and final session status | Closes the environment |

For a release run, the frontend builds its trial grid from `list_tasks`: each task ID times the release's trial count. Before it lists the tasks, the engine checks that it can serve all of them: their environments, failures, MCP servers, and the Dev/Test split rules. It resolves `--task-id` against that list, admits trials by the resource class the engine reports, and starts each trial by task ID. The engine reads the task from its own split file, derives the failures, injection parameters, and expected root causes from it, and refuses an unknown task ID before deploying. The engine also records the task's fingerprint, `benchmark_fingerprint`, in the trial's `run.json`. Runs without a release, such as ad-hoc task matrices and single tasks, send the full task row to the in-process engine; an engine container refuses task rows. Published task IDs never change: [`test_release_tasks.py`](../../tests/benchmark/test_release_tasks.py) pins the task IDs, resource classes, and deployed tasks of every published release.

The engine and frontend share trial directories: the engine writes `ground_truth.json` as it prepares or executes the timeline, and it records the validated answer, `submission.json`, there. `score` grades the trial from those two files and the frontend's infrastructure evidence flag alone, and returns the scores in its reply. The `Scores` fields are fixed in engine API version 1; metric names and values belong to the release, so a release can add or remove a metric without a new API version. The current protocol does not transfer all results as HTTP response data.

For engines returning `scheduled: true`, the frontend opens the gateway before starting the timeline and waiting for its agent-start boundary. It observes completion and revisions through `schedule_operation`; the engine performs failure injection, traffic changes, and recovery on the lab controller. Engines that omit this field keep their existing immediate-start behavior. Explicit scheduled tasks require an engine that supports this operation.

For a timed schedule, `fault_check` checks every currently active fault occurrence on its injecting instance. Planned recovery removes that occurrence from the presence requirement. With no active faults, the result is `not_applicable`; other active faults must still be present. A missing active artifact remains `absent`, and a scheduler failure remains an error. Checks hold the scheduler's mutation locks so injection and recovery cannot produce a partial observation. Agent observations of recovered faults remain valid evidence for the task's diagnosis.

The frontend records `ready: true` in the trial's `run.json` after `begin` returns. Failure handling and resume use that field to determine whether the agent received a valid task. The frontend asks the engine to score completed trials, including on resume when metrics are missing. It does not grade the answer itself. It sends an infrastructure failure it observed, or one recorded as the trial's `agent_error`, as the evidence flag. It then adds token, step, and tool-call counts and validity flags from the trial's traces, writes `eval_metrics.json`, and records `score_status` and `eval_metrics` in the trial's `run.json`.

### Unexpected worker exits

After readiness, the runner preserves a completed trial or a failure outcome the worker already recorded. For an unfinished result with a valid saved submission, it attempts to recover a counted `success` before classifying the exit. Resume keeps completed trials and retries incomplete slots, subject to the [batch resume rules](../operations/cli-reference.md#resume-and-replace-trials).

If the runner reaches worker-exit classification, the first matching rule sets the outcome.

1. A present `schedule-status.json` cannot be read or records an `error` → `infra_failed`.
2. The trace records an endpoint failure → `endpoint_failed`.
3. The exit error shows a sandbox or MCP gateway failure → `infra_failed`.
4. The worker exited on a signal and the trace ends with an unfinished model call → `endpoint_failed`.
5. The worker exited without a signal and the exception identifies an endpoint failure → `endpoint_failed`.
6. Any other worker exit → `infra_failed`.

Both outcomes are retryable with `--resume`. The elapsed-time test below applies to watchdog timeouts.

### Timeout outcome precedence

When `--case-timeout` stops a trial worker after the trial reached readiness, the parent watchdog classifies the trial in this order (for kills before readiness, the parent watchdog does not finalize a counted outcome—the worker may record `outcome=aborted` during SIGTERM cleanup or leave no outcome, and either way the slot stays incomplete and retryable by `--resume`):

| Precedence | Condition | Outcome |
| --- | --- | --- |
| 1 | A valid `submission.json` exists, and any present `schedule-status.json` records `completed: true` with no `error` | `success` (counted) |
| 2 | A present `schedule-status.json` is unreadable or records an `error` | `infra_failed` (retryable) |
| 3 | The trace recorded an endpoint failure | `endpoint_failed` (retryable) |
| 4 | Either `nika.jsonl` has no `agent_start` event or `messages.jsonl` has no qualifying activity event, such as a model, tool, native harness, or `diagnosis_frozen` event | `infra_failed` (retryable) |
| 5 | The trace ends inside a model call, and model calls account for at least 80% of elapsed agent time when NIKA classifies the trial | `endpoint_failed` (retryable) |
| 6 | Otherwise | `agent_failed` (counted) |

For the 80% test, elapsed agent time starts at `agent_start` when available and ends when the watchdog classifies the trial after stopping the worker. If the trace still has an unfinished model call, its measured duration extends through classification and can include time spent shutting down the worker.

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

The frontend starts one engine container for the run and closes it when the run ends. The service also watches the frontend process. It binds to host loopback and requires the run token on lifecycle requests. Each trial's MCP gateway has its own session token; the frontend keeps the phase token from the agent.

The container shares the host's Docker daemon, network and process namespaces, and NIKA state directories. It mounts the Docker socket, network namespace directory, results, runtime state, cache, Containerlab working directory, and Kathará settings. It uses the frontend user's UID, GID, and username, so host CLI commands can find the engine's sessions. Environments run as sibling containers on the host.

The engine container runs with `--privileged` and passwordless `sudo`, which give its code root-equivalent access to the host. Run engine images and Git references you trust. Agent isolation uses the separate [agent sandbox](../operations/agent-sandbox.md).

Use `nika session ps`, `nika exec`, and `nika session close` to inspect and close sessions. Cleanup of a pinned trial restarts its recorded engine image when needed, so the engine that deployed the environment also tears it down. Session metadata and trial artifacts remain part of the shared frontend/engine interface.

| Execution mode | In-process engine | Release with a pinned engine |
| --- | --- | --- |
| Native | Supported | Supported through an engine container |
| NIKA Remote | Supported | Rejected before deployment |
| Firecracker | Supported | Rejected before deployment |

See [Remote execution](../operations/remote.md) and [Firecracker execution](../operations/firecracker.md) for configuration. Pinned remote engines remain follow-up work in [#308](https://github.com/sands-lab/nika/issues/308).

### Recorded engine for offline scoring

For pinned runs, offline scoring starts the exact Docker image recorded at `provenance.engine.image` in the `run.json` next to the `trials/` directory. If `run.json` is absent or lacks both `provenance` and `provenance_history`, NIKA checks the legacy `benchmark_job.json` beside it. Without run-level engine provenance, a copied trial directory is scored by the installed NIKA scorer. All recorded launches must agree on the image ID, and the image must be present locally. When the image has no NIKA commit label, the local release manifest's `engine.image` must resolve to that ID. See [`pinned_run_engine`](../../src/nika/workflows/benchmark/provenance.py) and [`recorded_engine` and `recorded_trial_engine`](../../src/nika/benchmark_engine/__init__.py).

## C. Agent interface

The agent interface consists of the task description, MCP tools and their schemas, phase rules, diagnosis access policy, tool output limits, answer format, resource and fault catalogs, and telemetry. The release's engine serves its gateway and tools, so changes to the current frontend do not replace a pinned engine's tool implementations.

During diagnosis, agents use the permitted network tools. During submission, the gateway allows only the task server, whose `submit` tool validates and records `{is_anomaly, root_causes}`. The frontend controls the phase transition and freezes the diagnosis report. In unstructured mode, the frontend's report mapper produces the answer from that report and the frozen catalogs.

The gateway limits tool result text to 10,000 characters, with truncation notes and elision markers added outside the limit. See [Tool output limit](../agents/mcp-servers.md#tool-output-limit) for the retained text and list-item rules.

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

Before a trial opens its gateway or launches an agent, the engine must store a fresh `agent_session_id` in the shared [`SessionStore`](../../src/nika/utils/session_store.py) record keyed by `session_id` (writing it only to `run.json` does not satisfy the contract). After trimming whitespace from both values, `agent_session_id` must be nonblank and differ from `session_id`. If that check fails, the frontend refuses to launch the agent and the current engine refuses to open the MCP gateway. The frontend reads `agent_session_id` from that record for the sandbox name, the agent's workspace path, and the MCP `X-Session-Id` header.

Engines that manage their own session setup should generate the ID with [`make_agent_session_id()`](../../src/nika/utils/agent_session_id.py); any custom generator must produce a fresh, opaque, path-safe ID that is also a valid HTTP header value. Use the same character set as `make_agent_session_id()` for custom IDs because the phase transition uses the ID as an unescaped URL path segment. Standard session setup ([`Session.init_session()`](../../src/nika/utils/session.py)) and Firecracker restore ([`remote_rebind_session()`](../../src/nika/remote/workflows.py)) already write a fresh ID to the shared record.

Agent harnesses use MCP tools rather than direct container access. Changes to what the agent observes or how NIKA evaluates its answer must follow the [versioning policy](../../VERSIONING.md).

## D. Results schema

The results schema distinguishes the frontend that ran the agent from the engine that ran the environment. [`provenance.py`](../../src/nika/workflows/benchmark/provenance.py) defines the current schema and builds run provenance.

| File | Writer | Contents |
| --- | --- | --- |
| Run-directory `run.json` | Frontend | Configuration, budgets, schema version, provenance |
| Trial-directory `run.json` | Frontend and engine through shared session state | Trial identity, readiness, outcome, and score status |
| `nika.jsonl`, `messages.jsonl`, `model_calls.jsonl` | Frontend and environment event collection | Lifecycle events, agent messages, model calls |
| `tool_calls.jsonl` | Engine gateway | Recorded MCP calls |
| `submission.json`, `ground_truth.json` | Engine | Validated answer and injected failures |
| `eval_metrics.json` | Frontend, with scores from the engine's `score` reply | Scores, token, step, and tool-call counts, and validity flags |

Run-directory `run.json` records `schema_version: 1` and `provenance.frontend`, `provenance.engine`, and `provenance.host`. These blocks include the frontend version and commit, engine API and commit, pinned engine reference and image ID when applicable, and environment host Docker and kernel versions. For an ad-hoc batch, the engine release is null. An in-process engine has no pinned tag or image.

On resume, the frontend records changed provenance in `provenance_history`; it refuses a different schema version. Leaderboard packaging carries the schema version and provenance into `results/identity.yaml`, and validation rejects unsupported schema versions. Records written before the schema field existed use version 1.

## Contract versions

Two interface versions serve different readers:

| Field | Covers | Current supported value |
| --- | --- | --- |
| `engine.api.version` in the release manifest | Engine lifecycle API, manifest interpretation, and engine-written results | `1` |
| `schema_version` in run-directory `run.json` | Frontend-written run records | `1` |

Backward-compatible additions retain the interface version. The frontend ignores reply fields it does not know, so an engine can add reply fields within a version. The engine refuses fields it does not know in a trial request (`TrialRequest`) or a gateway request (`GatewayRequest`), so it never runs a trial or opens a gateway without a setting the frontend asked for. A breaking change requires another supported version. Engine API version 1 may still change incompatibly until a release tag pins an engine that serves it. The frontend rejects unsupported versions before running a release or reading its results. These interface versions do not replace the benchmark version or determine whether a change needs an edition, revision, or patch; use the [versioning policy](../../VERSIONING.md) for that decision.

## Verify an integration

Run the [engine container E2E tests](testing.md#verify-benchmark-engines) to exercise the normal release workflow. They check successful oracle diagnosis, ground truth, failure presence after injection and during the trial, tool calls, provenance, and removal of owned runtime resources. The manual release verification workflow also compares pinned-engine scores with the in-process engine. Keep changes to task data, injection, tool behavior, and scoring separate from frontend execution changes so reviewers can assess their effect on benchmark reproducibility.
