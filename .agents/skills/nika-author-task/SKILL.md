---
name: nika-author-task
description: Add or change a NIKA benchmark building block. Use when you add a network environment (a NetEnvSpec scenario) or an injectable root-cause Failure subclass. Also use it for business traffic of an environment, or for benchmark tasks that use them. Covers capability-driven placement and shared helpers. Covers the failure catalog in specs/failure-sources.json and the regeneration of specs/generated/failures/, the coverage matrix and the candidate pool. Covers live verification in a Docker-backed session with nika exec, and closing that session with nika session close.
---

# Author a NIKA environment, failure or task

A task combines an environment, failures and traffic. This skill gives the order of work for each part. The order keeps each part capability-driven, reproducible and verified in a real session. The worked code examples are in [Create benchmark tasks](../../../docs/development/creating-benchmark-tasks.md). The contracts are [scenario validation](../../../specs/scenario-validation.md), the [fault lifecycle](../../../specs/fault-lifecycle.md) and the [failure reference](../../../specs/failure-reference.md).

## 1. Check what already exists

```shell
uv run nika env list
uv run nika failure list
uv run nika failure describe <failure>
```

* Reuse an existing environment when it covers the topology. Check its sizes, backends, device profiles and protocol options.
* Reuse an existing failure when it models the same root cause on the same resource. A new symptom of an existing root cause is not a new failure.
* Base every new environment and failure on a real incident, a standard, vendor practice or an established failure mode. Keep the source for step 4.

If a task only combines an existing environment and failure, skip to step 4 and write the task file.

## 2. Add an environment

1. Create `src/nika/net_env/<scenario>/scenario.py` with a `SCENARIOS` tuple of `NetEnvSpec` entries. Keep its imports light so `nika env list` works without an emulator.
2. Implement the `NetworkEnvBase` subclass in the same package. Declare each machine with `declare_machine()` before `load_machines()`.
3. Put all scenario metadata on the `NetEnvSpec`: `tags`, `topo_size`, `supported_backends`, `backend_bindings`, `device_profiles`, `capabilities` and `variant_capabilities`. Use only capability constants from `src/nika/net_env/capabilities.py`.
4. Keep `benchmark_excluded=True` until the environment passes step 5.
5. Implement `startup_verify_lab()` (bounded readiness) and `verify_lab()` (full healthy check). Both return `build_lab_verify_result(...)` with stable boolean `checks`.
6. Override environment hooks instead of editing shared code: `target_roles()`, `default_probe_path()`, `host_probe_path()`, `business_workload()`, `traffic_demands()` and the capability adapters such as `isp_bgp_capability()`.
7. Pin images with `nika_image("<name>")` or `repo:tag@sha256:<digest>`.

Do not do the following:

* Add the scenario name to a shared list, registry, verifier or `if` branch.
* Import another scenario package, or import `nika.failures` from `net_env`.
* Change the normal startup path for a synthesis or formal-validation experiment unless the user asks.

The [scenario authoring checklist](../../../specs/scenario-validation.md#scenario-authoring-checklist) lists every field and adapter. The scoped rules are in [`src/nika/net_env/AGENTS.md`](../../../src/nika/net_env/AGENTS.md).

## 3. Add a failure

1. Name the root cause and the resource it changes. Choose the failure domain directory under `src/nika/failures/`.
2. Write one `Failure` subclass with `failure_domain`, `root_cause_name`, `description` and a Pydantic `Params` model. Inherit `HostFailure` only when the changed resource is always `params.host_name`. Otherwise implement `root_cause_resources(params)`.
3. Declare compatibility with `TAGS`, `required_scenario_capabilities`, `supported_backends` and, for vendor routers, `native_router_operations`.
4. Implement `inject_fault()`, `verify_fault()` and `recover_fault()`. Save the original state on injection, restore it on recovery, and read it back before you report success.
5. Declare benchmark targets with `BENCHMARK_TARGETS` and `benchmark_inject_params(ctx)`. Draw every random choice from `ctx.rng`. Add `benchmark_inject_options(ctx, base)` when the default targets are too broad.
6. Implement `oracle_playbook()` with MCP tool calls that the agent can make on the target node.
7. If the symptom needs traffic, set `SYMPTOM_WORKLOAD` and implement `symptom_workload_target(inject)`.

Place a helper that two or more failures or domains share in `src/nika/failures/support/`. Do not import one concrete failure domain from another, and do not read private `failure._*` attributes outside the defining domain. Keep `description` free of the injection method, artifact names and verification evidence. The scoped rules are in [`src/nika/failures/AGENTS.md`](../../../src/nika/failures/AGENTS.md).

## 4. Record evidence, regenerate views and write tasks

1. Add the failure's reference fields, mechanism and public evidence to `specs/failure-sources.json`. Do not edit `specs/generated/failures/` by hand. The first command below regenerates it.
2. Regenerate the derived views and review each diff:

   ```shell
   uv run python scripts/failure_sources.py --require-complete --write-docs
   uv run python scripts/render_coverage_matrix.py --write-docs
   uv run nika benchmark generate
   ```

3. If generation drops a target you expected, read the printed rejection counts. `no_reference_diagnosis` means the playbook has no step that shows the fault on that node.
4. Write ad-hoc task files outside `benchmark/working/` and `benchmark/releases/`, for example `benchmark/<name>.yaml`. Never edit generated or published task data by hand.

A change to compatibility, taxonomy, root-cause identity, ground truth or a registry is a benchmark contract change. Classify it and collect evidence with the [nika-change-contract skill](../nika-change-contract/SKILL.md).

## 5. Verify in a live session

Unit tests do not show that an incident, traffic pattern or recovery works. Run the change in a real Docker-backed session. Record the default network interface and route of the host before you start. Compare them after you close the session.

```shell
uv run nika env run <scenario>
uv run nika exec --session_id <id> <node> "<command>"
uv run nika failure inject <failure> --session_id <id> --set <param>=<value>
uv run nika failure ps --session_id <id>
uv run nika exec --session_id <id> <node> "<command>"
uv run nika agent run --agent oracle --session_id <id>
uv run nika session close --session_id <id> -y
```

Check each item separately:

* The healthy environment passes its readiness and healthy checks.
* `nika failure inject` reports a verified injection.
* `nika exec` shows the symptom that the failure defines. Examples are lost reachability, a missing route, a down protocol session, changed counters, traffic loss or a telemetry change.
* Recovery restores the healthy behavior, not only the configuration line.
* The oracle diagnoses the fault through agent-visible tools and writes `oracle.json`.
* `uv run nika benchmark run --config <tasks.yaml> -a mock` completes without model credentials.

For a vendor router profile, also run `uv run nika benchmark validate-profiles --environment <scenario> --device-profile <profile>`.

## 6. Close the session and finish

1. Close every session you started with `nika session close --session_id <id> -y`, even after a failed check. Never run `nika session wipe` unless the user asks.
2. Confirm that no container, network or namespace from your sessions remains. Confirm that the default interface and route of the host are unchanged.
3. Keep a small offline regression test only when it covers a durable guarantee, with exactly one tier marker. Follow [`tests/AGENTS.md`](../../../tests/AGENTS.md).
4. Run `uv run ruff format && uv run ruff check`, and review the diff for unrelated changes.
5. Update the [network scenario catalog](../../../docs/operations/network-scenarios.md) or the matching family guide when user-visible environment behavior changes.
