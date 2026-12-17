# NIKA specifications

Start here when changing what NIKA accepts, exposes, records, or scores. Each contract has one authoritative home describing observable behavior on this branch. The [user guides](../docs/README.md) explain how to use NIKA. The [architecture overview](architecture.md) defines package layers, enforced boundaries, ownership, and API stability.

Before changing a catalog or count, run `uv run nika env list`, `uv run nika failure list`, and `uv run nika agent list`.

## Where a rule belongs

Use a Python type or protocol for a caller's interface. Use a validated schema at an input boundary where malformed data must be rejected, because type annotations alone do not validate JSON. Put observable behavior in tests that exercise the caller's path, including rejection cases. Use prose for the meaning of a rule, compatibility decisions, and limits of verification.

For example, [`TrialRequest`](../src/nika/engine_protocol.py) validates which task source the frontend may send. [`ResolvedTask`](../src/nika/benchmark_engine/tasks.py) describes what the engine deploys. The [release tests](../tests/benchmark/test_release_tasks.py) verify that a caller cannot override a published answer and that each resolved task keeps its original fingerprint, using expectations independent of the implementation under test.

## Find a contract

| Change | Authoritative contract | Check the boundary |
| --- | --- | --- |
| Architecture, package layering, and public API | [Architecture](architecture.md) and [`pyrightconfig.json`](../pyrightconfig.json) | [Architecture and API gate](../tests/ci/test_authoring_boundaries.py) and [agent isolation](../tests/agent/test_agent_isolation_contract.py) |
| Test tiers, CI gates, and CI path planning | [Test contracts](testing.md) | [Tier enforcement](../tests/conftest.py) and [CI planner](../tests/ci/test_plan.py) |
| Self-hosted review runners, docs review, and submission-audit CI | [Review runners](review-runners.md) | [Audit tests](../tests/skills/test_submission_audit.py) |
| Python launches and rollout rewards | [Task definitions](benchmark-construction.md#task-definitions) and [trial outcomes](benchmark-contracts.md#counted-agent-failures) | [Python launches](../tests/nika/test_state_dir.py) and [rollout results](../tests/nika/test_rollout_contract.py) |
| CLI task selection and option forwarding | [Command definitions](../src/nika/cli/commands/), [shared options](../src/nika/cli/run_options.py), and [Benchmark construction](benchmark-construction.md) | [Agent task mode](../tests/nika/cli/test_agent_task_mode.py) and [CLI smoke checks](../tests/nika/cli/test_cli_smoke.py) |
| Harness discovery, `agent` SDK, workspace schemas, diagnosis, submission, `ReportMapper`, proxy, and traces | [Agent integration](agent-integration.md) | [External agents](../tests/agent/test_external_agents.py), [phase transitions](../tests/agent/test_diagnosis_agent.py), [gateway phase access](../tests/agent/test_mcp_client_freeze.py), [model agreement](../tests/nika/evaluator/test_report_mapper.py), [agent identity](../tests/benchmark/test_agent_session_boundary.py) |
| Scenario authoring, session cleanup, runtime services, healthy checks, and Batfish/SONiC limits | [Scenario validation](scenario-validation.md) | [Scenario discovery](../tests/nika/net_env/test_scenario_discovery.py), [report completeness](../tests/nika/net_env/test_validation_contract.py), [Batfish verification](../tests/nika/validation/test_batfish_verifier.py), [packet capture](../tests/nika/service/test_packet_capture.py) |
| Scenario synthesis, NetKAT/Batfish acceptance, and stored netlab configs | [Scenario verification](scenario-verification.md) | [Routing requirements](../tests/nika/validation/test_benchmark_routing.py) and [stored configurations](../tests/nika/net_env/test_rendered_configs.py) |
| Fault identity, vendor fault ops, host-side link faults, symptoms, and recovery | [Fault lifecycle](fault-lifecycle.md) | [Resource mapping](../tests/nika/failures/test_resource_mapping.py), [recovery lifecycle](../tests/nika/failures/test_recovery_lifecycle.py), [reference diagnosis](../tests/nika/failures/test_oracle_playbooks.py), [live failure check](../tests/nika/failures/test_failure_e2e.py) |
| Failure evidence and coverage matrix | [Failure reference](failure-reference.md), [sources](failure-sources.json), and [generated coverage matrix](generated/coverage-matrix.md) | [Registry and generated reference](../tests/documentation/test_failure_sources.py) and [release and registry coverage](../tests/documentation/test_coverage_matrix.py) |
| Task authoring, generation, selection, migration, admission, splits, twins, identity, scheduling, and workloads | [Benchmark construction](benchmark-construction.md) | [Task files](../tests/benchmark/test_task_files.py), [candidate catalog](../tests/benchmark/test_candidate_catalog.py), [release admission](../tests/benchmark/test_release_admission.py), [trials and resume](../tests/benchmark/test_trials.py) |
| Release manifest, Contract B lifecycle, Contract C gateway, Contract D trial records, scoring, and Oracle | [Benchmark release contracts](benchmark-contracts.md) | [Release tasks](../tests/benchmark/test_release_tasks.py), [score replies](../tests/benchmark/test_score_reply.py), [engine integration](../tests/benchmark/test_engine_container_e2e.py) |
| Leaderboard packaging, validation, audit ranking, and Inspect session viewer | [Leaderboard internals](leaderboard-internals.md) | [Package validation](../tests/leaderboard/test_pack_validate.py) and [Inspect viewer](../tests/nika/inspect/test_inspect_viewer.py) |

## Check a change locally

Run the tests for the boundary you changed. For example, verify external harnesses, report handoff, and mapper agreement offline without model credentials or labs:

```shell
uv run pytest -q tests/agent/test_external_agents.py tests/agent/test_diagnosis_agent.py tests/nika/evaluator/test_report_mapper.py
```

For task resolution or grading changes, check published task fingerprints and saved score fixtures:

```shell
uv run pytest -q -m contract tests/benchmark/test_release_tasks.py tests/benchmark/test_score_reply.py
```

These checks do not deploy a network. Follow the [testing guide](../docs/development/testing.md) for deployment, tool access, and fault verification.

## Change a contract

1. **Identify the boundary first.** Name the caller and the guarantee at risk. Write the expected result for one valid input and one failure or boundary input. For a refactor, cite the unchanged guarantee and how you verified equivalence. For a bug, reproduce the violation.
2. **Agree on the design before the code.** A small fix with an obvious design updates its contract in the same PR. A change that needs design decisions, such as one that spans components, changes a contract, or restructures packages, starts with a design in the draft pull request description: the problem, goals and non-goals, the [preserved behavior](architecture.md#boundaries) it must keep, alternatives considered, the files it changes, and a verification plan that names a test or lab run for each guarantee. The maintainer approves the design before implementation starts. A change spanning several PRs uses a design proposal instead. A proposal does not alter a current contract until its guarantees ship.
3. **Keep one home per rule.** Update the contract and its tests in the same PR as the behavior change. Link to schemas, registries, and generated artifacts instead of duplicating them. Update user guides when reader actions change. A behavior-preserving refactor requires verification evidence, not prose churn.
4. **Review both directions.** Match each changed rule to its implementation and a test that can fail. Match each changed observable behavior to the rule it affects, and state any verification gap explicitly. Before the PR is ready, check every statement in the specs and guides that the change touches against the code.
5. **Review with fresh context.** Give the design or the finished change to reviewers that have not seen the author's conversation or conclusions, only the design, the specs, and the code, and ask them for every flaw they can find. Record each finding with its resolution in the PR. A review does not replace tests.

### Evidence for a pull request

Link the affected contract section, state what changed or stayed invariant, and map each guarantee in the verification plan to the check that shows it, listing any unverified paths. Apply the [versioning policy](../VERSIONING.md) to frontend changes as well: any change to what an agent observes or how its answer is scored requires a new benchmark revision, and published releases stay unchanged.

For example, refactoring report freezing must preserve the exact frozen report passed to submission and keep diagnosis tools blocked during submission. Verify a valid report, a blank report, and the phase boundary; a passing end-to-end score alone does not prove those properties.

## Implementation map

| Area | Owning implementation |
| --- | --- |
| Host config and utilities | [`config.py`](../src/nika/config.py), [`utils/polling.py`](../src/nika/utils/polling.py), [`utils/session_store.py`](../src/nika/utils/session_store.py), [`utils/session_index.py`](../src/nika/utils/session_index.py), [`utils/trace_events.py`](../src/nika/utils/trace_events.py) |
| Run configuration and providers | [`run_config/schema.py`](../src/nika/run_config/schema.py), [`run_config/loader.py`](../src/nika/run_config/loader.py), [`run_config/providers.py`](../src/nika/run_config/providers.py), [`config/nika.example.yaml`](../config/nika.example.yaml) |
| Low-level probes | [`probes/`](../src/nika/probes/) (`collection`, `exec`, `network`, `routing`, `results`) |
| Task, incident, schedule, and identity | [`nika`](../src/nika/__init__.py), [`task.py`](../src/nika/task.py), [`incident.py`](../src/nika/incident.py), [`schedule.py`](../src/nika/schedule.py), [`task_identity.py`](../src/nika/task_identity.py), [`benchmark.py`](../src/nika/benchmark.py) |
| Scenarios and topology | [`net_env/scenario.py`](../src/nika/net_env/scenario.py), [`net_env/capabilities.py`](../src/nika/net_env/capabilities.py), [`net_env/net_env_pool.py`](../src/nika/net_env/net_env_pool.py), [`net_env/base.py`](../src/nika/net_env/base.py), [`net_env/contract.py`](../src/nika/net_env/contract.py), [`topology/`](../src/nika/topology/) |
| Failures, vendor fault ops, and RCA | [`failures/registry.py`](../src/nika/failures/registry.py), [`failures/base.py`](../src/nika/failures/base.py), [`failures/rca/`](../src/nika/failures/rca/), [`platforms/`](../src/nika/platforms/) (`registry`, `spec`, `fault_ops`, `fault_ops_facets`), [`runtime/shared/host_tc.py`](../src/nika/runtime/shared/host_tc.py) |
| Validation, verification, and workloads | [`validation/`](../src/nika/validation/), [`workflows/validation/`](../src/nika/workflows/validation/), [`traffic/workload.py`](../src/nika/traffic/workload.py), [`traffic/profiles.py`](../src/nika/traffic/profiles.py), [`service/packet_capture/`](../src/nika/service/packet_capture/) |
| Release catalog and provenance | [`release/`](../src/nika/release/) (`catalog`, `freeze`, `official`, `provenance`, `resource_class`, `load_config`, `admission_receipt`, `network_identity`, `materialize`) |
| Execution primitives | [`execution/`](../src/nika/execution/) (`env_start`, `fault_inject`, `schedule`, `presence`, `grading`, `session_close`, `sandbox_hooks`, `monitoring_hooks`, `containers`, `sessions`, `trial_lab`) |
| Benchmark engine and Contract B protocol | [`engine_protocol.py`](../src/nika/engine_protocol.py), [`benchmark_engine/protocol.py`](../src/nika/benchmark_engine/protocol.py), [`benchmark_engine/engine.py`](../src/nika/benchmark_engine/engine.py), [`benchmark_engine/server.py`](../src/nika/benchmark_engine/server.py), [`benchmark_engine/client.py`](../src/nika/benchmark_engine/client.py), [`benchmark_engine/container.py`](../src/nika/benchmark_engine/container.py), [`remote/`](../src/nika/remote/), [`firecracker/`](../src/nika/firecracker/) |
| MCP gateway and submission freeze | [`mcp/registry.py`](../src/nika/mcp/registry.py), [`mcp/servers/`](../src/nika/mcp/servers/), [`mcp/gateway/`](../src/nika/mcp/gateway/), [`mcp/submission.py`](../src/nika/mcp/submission.py) |
| Agent SDK, registry, and sandboxes | [`agent`](../src/agent/__init__.py), [`agent/base.py`](../src/agent/base.py), [`agent/runtime/contract.py`](../src/agent/runtime/contract.py), [`sdk/python/`](../sdk/python/), [`agents/registry.py`](../src/nika/agents/registry.py), [`agents/pipeline.py`](../src/nika/agents/pipeline.py), [`agents/sandbox/`](../src/nika/agents/sandbox/) |
| Scoring (engine) and evaluation (frontend) | [`evaluator/`](../src/nika/evaluator/) (`scoring`, `score_status`, `submissions`, `validity`), [`evaluation/`](../src/nika/evaluation/) (`report_mapper`, `model_client`, `trace_parser`, `result_log`, `llm_judge`, `traces`) |
| Benchmark orchestration and batch runner | [`workflows/benchmark/run.py`](../src/nika/workflows/benchmark/run.py), [`engine_lifecycle.py`](../src/nika/workflows/benchmark/engine_lifecycle.py), [`batch_scheduler.py`](../src/nika/workflows/benchmark/batch_scheduler.py), [`worker_pool.py`](../src/nika/workflows/benchmark/worker_pool.py), [`admit.py`](../src/nika/workflows/benchmark/admit.py), [`trial_execution.py`](../src/nika/workflows/benchmark/trial_execution.py), [`_oracle_worker.py`](../src/nika/workflows/benchmark/_oracle_worker.py) |
| Leaderboard, audit, metrics, inspect, and UI | [`workflows/leaderboard/`](../src/nika/workflows/leaderboard/), [`audit/`](../src/nika/audit/), [`metrics/run_progress.py`](../src/nika/metrics/run_progress.py), [`metrics/exporter.py`](../src/nika/metrics/exporter.py), [`inspect/`](../src/nika/inspect/), [`rollout/`](../src/nika/rollout/), [`cli/`](../src/nika/cli/), [`tui/`](../src/nika/tui/) |
| Test suites and contract gates | [`tests/`](../tests/), [`tests/ci/test_authoring_boundaries.py`](../tests/ci/test_authoring_boundaries.py), [`tests/ci/plan.py`](../tests/ci/plan.py), [`pyrightconfig.json`](../pyrightconfig.json) |
