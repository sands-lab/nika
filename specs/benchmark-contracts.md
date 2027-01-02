---
scope:
  - src/nika/engine_protocol.py
  - src/nika/benchmark_engine/**
  - src/nika/release/**
  - src/nika/workflows/benchmark/engine_lifecycle.py
tests:
  - tests/benchmark/test_engine_fence.py
  - tests/benchmark/test_protocol_negotiation.py
  - tests/benchmark/test_engine_container_e2e.py
status: implemented
---

# Benchmark release contracts

Use the benchmark engine interface to connect the current NIKA frontend with the environment, failure, tool, and scoring code selected by a benchmark release. This overview defines the split between frontend and benchmark engine and the contract versions, and links the files that specify the four release boundaries (Contracts A through D) and release scoring. The [versioning policy](../VERSIONING.md) governs release compatibility and evaluation-affecting changes.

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

### Container, sessions, and execution modes

The frontend starts one engine container per run, closes it when the run ends, and uses a loopback-bound HTTP service requiring the run's `NIKA-Engine-Token` header. The container mounts the host Docker socket, network namespaces, results, runtime state, cache, Containerlab working directory, and Kathara settings with the frontend user's UID/GID/username, running environments as sibling containers with `--privileged` and passwordless `sudo`. Run only trusted engine images and Git references; agent isolation relies on the separate [agent sandbox](../docs/operations/agent-sandbox.md).

Close pinned trials through the engine that deployed them, recovering the recorded image when needed, and keep the engine session record separate from the frontend trial record. An engine container's first request for a trial can be `stop_trial` (for example when cleaning up a trial from an earlier run), and an engine must serve multiple trials concurrently.

| Execution mode | In-process engine | Release with a pinned engine |
| --- | --- | --- |
| Native | Supported | Supported through an engine container |
| NIKA Remote | Supported | Engine on the lab host, sandboxed agent on the frontend |
| Firecracker | Supported | Engine in a disposable VM, sandboxed agent on the host |

## A. Release manifest

[Release manifest](contracts/release-manifest.md) defines `RELEASE.yaml`: the engine pin and image, official release reads, local image builds, release selection, split validation, and the `evaluation` constraints on release runs. Rule IDs: `A-MANIFEST-*`, `A-IMAGE-*`.

## B. Lifecycle protocol

[Lifecycle protocol](contracts/lifecycle-protocol.md) defines the engine operations from `describe` to `stop_trial`, scheduled timelines, scoring requests, fault presence, counted agent failures, trial states, remote and VM execution, and attempt ownership during recovery. Rule IDs: `B-*`.

<a id="counted-agent-failures"></a>
[Counted agent failures](contracts/lifecycle-protocol.md#counted-agent-failures) defines outcome classes and score status for failed trials.

## C. Agent interface

[Agent interface](contracts/agent-interface.md) defines what the release engine owns for the agent: per-trial MCP gateways, diagnosis access, the submission phase, structured and unstructured submission, and the two session IDs of a trial. Rule IDs: `C-*`.

## D. Results schema

[Results schema](contracts/results-schema.md) defines run and trial records, their writers, schema versions and provenance, the published `environment` map, and lifecycle stage rows. Rule IDs: `D-*`.

## Release scoring

[Scoring](contracts/scoring.md) defines the `Scores` reply, leaderboard aggregation, detection, localization and RCA metrics, and the Oracle reference solver. Rule IDs: `SCORE-*`.

## Contract versions

| Field | Scope | Supported value |
| --- | --- | --- |
| `engine.api.version` | Engine lifecycle API, manifest format, and engine-written files | `1` (pinned by published releases `0.1.0`, `0.2.0`, and `0.3.0`) |
| `schema_version` | Frontend-written run records (`run.json`, traces, `identity.yaml`) | `1` |

Within a version, changes are strictly backward-compatible: the frontend ignores unknown reply fields, while the engine rejects unknown fields in `TrialRequest` and `GatewayRequest` so it never runs with an unrecognized option. Because releases `0.1.0`, `0.2.0`, and `0.3.0` pin API v1, API v1 is frozen against incompatible changes; any breaking change requires adding a new integer version in [`nika.engine_protocol`](../src/nika/engine_protocol.py) or [`nika.release.provenance`](../src/nika/release/provenance.py) while retaining support for published engines. See [Public API versioning](architecture.md#public-python-api-stability-versioning-and-deprecation-policy) and [VERSIONING.md](../VERSIONING.md).

## Verify an integration

Run the [engine container E2E tests](../docs/development/testing.md#verify-benchmark-engines) to verify oracle diagnosis, ground truth, fault presence across all phases, tool calls, provenance, and owned-resource cleanup. Keep changes to task data, injection, tool behavior, and scoring separate from frontend execution changes.
