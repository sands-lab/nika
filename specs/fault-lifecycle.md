# Fault lifecycle contract

Define one [`Failure`](../src/nika/failures/base.py) subclass per root cause. The [registry](../src/nika/failures/registry.py) discovers every failure class and uses the same identity for detection, localization, and root-cause analysis. Follow [Create benchmark tasks](../docs/development/creating-benchmark-tasks.md#add-an-injectable-failure) for a worked example.

For a cable fault, the target interface identifies a link and [link failures](../src/nika/failures/link_interface/link.py) report the link as the root cause; an interface-specific misconfiguration reports the interface. A failed ping alone never establishes which resource changed.

## Registration and identity

- Declare `failure_domain`, `root_cause_name`, and a Pydantic `Params` model on the class (`META` is auto-generated; `Params` drives `nika failure describe` and YAML validation).
- Place the class under the matching domain directory in `src/nika/failures/`. Discovery imports every domain without loading Docker or Kathara so list and describe expose identical catalogs on frontend-only and lab hosts.
- Every failure ID must be unique; duplicate IDs, reserved aliases, inconsistent domains, or import errors fail discovery. Callers may filter a copy of the catalog without mutating subsequent lookups.
- `description` explains the root cause concisely for the agent submission ontology without leaking injection methods, artifact names, verification evidence, or differential shortcuts. `symptom_desc` holds optional symptom text and serves as fallback when `description` is omitted.
- Inherit `HostFailure` directly only when the sole mutated resource is always `params.host_name` (and declare `host_name` on `Params`). For conditional or non-node targets, implement `root_cause_resources(params)` without maintaining a second ground-truth table. Put shared non-node mappings on an unregistered base in the same module, never inheriting a resource mapping from another registered failure. Use `link_containing_endpoint` for controller-side cable faults (`link_down`, `link_flap`, `link_capacity_bottleneck`, `link_packet_corruption`) and `interface_on` when an interface itself is mutated. Verify with [`tests/nika/failures/test_resource_mapping.py`](../tests/nika/failures/test_resource_mapping.py) and see [Root-cause ground truth and scoring](../docs/benchmarks/root-cause-evaluation.md).

## Compatibility and targets

Offline failures resolve parameters, read `lab_backend`, and compute ground truth from the scenario alone; accessing `Failure.runtime` before binding a lab raises `RuntimeCapabilityError`.

[Parameter parsing](../src/nika/failures/base.py) binds the last valid parameters to the failure instance (including typed `Params`), validates explicit overrides without mutating the caller's model, and feeds scenario-derived targets into ground truth. [Offline materialization](../src/nika/failures/rca/materialize.py) resolves each fault once without starting a runtime, preserves fault order and credited resources on composites, restores prior targets and labels if validation fails, and refreshes derived endpoints when a typed override updates named fields. Verify with [`tests/nika/failures/test_resource_mapping.py`](../tests/nika/failures/test_resource_mapping.py).

- Declare compatibility on the class with `TAGS` (subset of scenario tags), optional `COMPATIBLE_COLUMNS` (shared sets in [`failures/support/compatible_columns.py`](../src/nika/failures/support/compatible_columns.py)), `supported_backends`, and `isp_protocol`. `Failure.is_compatible()` is the single compatibility predicate shared by the registry and benchmark generation.
- Declare `native_router_operations` when a failure can target native routers with a fault-operations provider (IOS XR, RouterOS, SONiC). List the [`RouterFaultOps`](../src/nika/failures/support/router_ops.py) method names invoked via `native_fault_ops()` or `router_fault_ops()` (or an empty set when acting outside the router OS, or `frr_shell` when the FRR path runs directly on SONiC). Leaving `native_router_operations = None` restricts the failure to FRR and Linux nodes. Generation drops native targets whose provider lacks any listed operation, avoiding separate vendor-by-failure tables.
- SR Linux has no `RouterFaultOps` provider; failures support it by listing `"containerlab"` in `supported_backends` and handling its `containerlab` branch. Without `supported_backends`, a failure runs on Kathara and on Containerlab with SONiC routers only.
- Leave `TRAFFIC_PROFILE` unset unless baseline scenario traffic cannot expose the symptom ([baseline traffic](../docs/operations/network-scenarios.md#baseline-traffic-in-generated-tasks)), because a failure-specific traffic profile hints at the fault class.
- Set `minimum_path_rate_kbps` when symptoms require a faster path than the fault's slowdown so generation skips profiles with lower `NetworkEnvBase.path_rate_limit_kbps`.
- Declare benchmark targets on the class (`benchmark_inject_params(ctx)` drawing only from `ctx.rng`, `BENCHMARK_TARGETS` in `{"node", "link", "canonical"}`, plus `BENCHMARK_TARGET_ROLE`, `BENCHMARK_POINT_TO_POINT`, `BENCHMARK_TUNNEL_IFACE`, and optional `benchmark_inject_options`, `validate_benchmark_inject`, or `coordinate_benchmark_inject` with `BENCHMARK_COORDINATES`). Shared helpers live in [`failures/support/benchmark_targets.py`](../src/nika/failures/support/benchmark_targets.py).

### Vendor fault operations and link actuation

Failure classes stay vendor- and backend-neutral by delegating router OS mutations and host-side link mutations to two shared abstractions:

| Abstraction | Owning modules | Contract |
| --- | --- | --- |
| `RouterFaultOps` and protocol facets | [`failures/support/router_ops.py`](../src/nika/failures/support/router_ops.py), [`failures/support/router_ops_facets.py`](../src/nika/failures/support/router_ops_facets.py) (`BgpFaultOps`, `OspfFaultOps`, `IsisFaultOps`, `InterfaceFaultOps`, `NatTunnelVrfFaultOps`), and vendor providers in [`net_env/utils/iosxr/fault_ops/`](../src/nika/net_env/utils/iosxr/fault_ops/), [`net_env/utils/routeros/fault_ops/`](../src/nika/net_env/utils/routeros/fault_ops/), and [`net_env/utils/sonic/fault_ops.py`](../src/nika/net_env/utils/sonic/fault_ops.py) | `router_fault_ops()` dispatches to the node's vendor provider (`NativeRouterPlatform.fault_ops` on Kathara, `FAULT_OPS` on Containerlab) and returns `None` for FRR, SR Linux, and Linux nodes. Unimplemented operations raise `RuntimeCapabilityError`. Keep vendor CLI syntax and config parsing inside the vendor `fault_ops` modules, not in failure classes. |
| `HostTcController` | [`runtime/shared/host_tc.py`](../src/nika/runtime/shared/host_tc.py) | Applies link down, flapping, packet corruption, loss and capacity shaping to the host ports of a link on both backends (Kathará bridge ports and Containerlab host-side wires), outside the nodes that agents inspect. |

## Injection, evidence and diagnosis

Keep probes, failure helpers, and symptom evaluators separated across their enforced boundaries ([`tests/ci/test_authoring_boundaries.py`](../tests/ci/test_authoring_boundaries.py)):

| Package | Owns | Forbidden imports |
| --- | --- | --- |
| [`nika.probes`](../src/nika/probes/__init__.py) | Low-level execution, ping/HTTP/iperf, routing-state parsing, result builders, and batched `VerifyCollection` | Must not import `failures`, `net_env`, `validation`, `execution`, `release`, `benchmark_engine`, `agents`, or frontend packages |
| [`nika.failures.support`](../src/nika/failures/support/) and concrete failure domains | Injection, artifact verification (`verify_fault`), recovery, oracle playbooks, and shared cross-domain fault helpers | Must not import private `_` modules or symbols from `nika.validation`, nor import `benchmark_engine`, `agents`, or frontend packages |
| [`nika.validation.symptom`](../src/nika/validation/symptom/) | Symptom evaluation (`evaluate_symptom`) for tests and [restored case images](benchmark-contracts.md), with healthy baselines for comparison | May import only public symbols from `nika.failures.rca` and `nika.failures.support`; must never import private `_` symbols or any concrete failure domain package |

Rules for every concrete failure implementation:

- `inject_fault()` mutates only the selected lab instance and leaves no extra artifact that singles out the target beyond the root cause. Any supporting configuration required for a fault (such as a policy permitting a prefix flood) goes on every comparable device.
- NIKA removes two on-disk shortcuts automatically: startup deletes `/hostlab` on every Kathara node and snapshots FRR running configs; post-injection recreates every FRR router's saved config files with one shared timestamp.
- `verify_fault()` proves only that injection artifacts exist (nft, tc, config, process, quota) and must fail startup when absent. Put slow network-impact checks in `nika.validation.symptom.evaluate_symptom`, never in `verify_fault()`.
- Never read missing output as proof of absence. When a verify, recovery or symptom step expects a process, route or configuration statement to be gone, a timeout or empty reply must raise or leave the result unverified. Read processes with [`process_state()`](../src/nika/failures/support/recovery.py). A symptom probe that could not run reports `probe_not_measured`. Verify with [`tests/nika/failures/test_recovery_snapshots.py`](../tests/nika/failures/test_recovery_snapshots.py) and [`tests/nika/failures/test_symptom_contracts.py`](../tests/nika/failures/test_symptom_contracts.py).
- Start a symptom helper that outlives its check with [`HELPER`](../src/nika/validation/symptom/leftovers.py) and name its files `/tmp/probe-*`. A restored case image removes both after the symptom check passes and rejects the trial if any remain, because they mark the faulted host.
- Declare every inject key that the generator writes as a field of the failure's `Params`. Verify with [`tests/benchmark/test_candidate_catalog.py`](../tests/benchmark/test_candidate_catalog.py).
- Return results via [`build_verify_result(failure, verified, details)`](../src/nika/failures/base.py), which derives `fault_type` from the injecting failure (preserving ordered root-cause lists for multi-faults) and keeps exact evidence on failed recovery attempts. Verify with [`tests/nika/failures/test_recovery_lifecycle.py`](../tests/nika/failures/test_recovery_lifecycle.py).
- Declare `symptom_probe` and `symptom_class` on the failure. For `symptom_probe = "custom"`, define a static `custom_probes()` method that imports its probe functions locally and returns [`CustomProbes`](../src/nika/failures/base.py) with matching `baseline` and `symptom` checks taking `(failure, params)`. Verify bindings with [`tests/nika/failures/test_symptom_contracts.py`](../tests/nika/failures/test_symptom_contracts.py).
- [Routing symptom probes](../src/nika/validation/symptom/routing_probes.py) query only requested protocols and recheck pre-injection observers. IS-IS stub checks require a nonempty adjacency baseline for the same router (rejecting stale/missing plans with `no_healthy_adjacency_baseline`), interrupt the 10-second confirmation window on read errors, require withdrawal at all original observers with intact adjacencies for metric-style mismatch, and require loss of all original adjacencies plus prefix withdrawal at one or more direct neighbors for circuit-level mismatch. Verify with [`tests/nika/validation/test_isis_route_query.py`](../tests/nika/validation/test_isis_route_query.py).
- [Kubernetes Service probes](../src/nika/validation/symptom/k8s_probes.py) repeat the baseline request (body and predicate), requiring in one poll attempt that the target fails while every other observed Service retains its baseline status; selector mismatch also requires zero endpoints with ready original Pods, and zero replicas requires Deployment, Pod, and ready Pod counts all at zero. Verify with [`tests/nika/failures/test_k8s_http_probes.py`](../tests/nika/failures/test_k8s_http_probes.py).
- Implement `oracle_playbook(params)` for reference diagnosis through agent MCP tools ([playbook guide](../docs/benchmarks/oracle-solver.md#write-a-playbook-for-a-new-failure)) and list attributes persisted into session metadata in `RECORDED_ATTRS`.

### Device observations

For [OSPF area mismatch on SR Linux](../src/nika/failures/routing_control_plane/ospf.py), query individual router interfaces through the ordinary CLI tool. The [reference diagnosis](../tests/nika/failures/test_oracle_playbooks.py) must confirm differing area IDs on both ends of the link with both interfaces enabled, operational as point-to-point, and without a `Full` adjacency, where neighbor counts match returned records and each record carries an adjacency state; missing or truncated evidence cannot confirm a mismatch, and tool output limits remain unchanged.

The [oracle step builders](../src/nika/failures/support/oracle.py) select agent tools independently per target node (`router_name` for IOS XR and RouterOS; `device_name` for SR Linux and SONiC). Missing native commands fail explicitly; SONiC accepts a fallback FRR command only when accepted by the [SONiC CLI validator](../src/nika/service/containerlab/sonic_api.py). Preserve command, step order, evidence flag, saved output name, and retry policy. Verify with [`tests/nika/failures/test_oracle_playbooks.py`](../tests/nika/failures/test_oracle_playbooks.py) and [`tests/benchmark/test_device_profile_cases.py`](../tests/benchmark/test_device_profile_cases.py).

[Service address selection](../src/nika/service/lab/addresses.py) excludes loopback and telemetry addresses; host lookup and traffic discovery also exclude Kathara's Docker bridge and treat Containerlab `eth0` as management unless declared as a data link. [Pingmesh](../src/nika/telemetry/pingmesh.py) reads global addresses only on planned interfaces. Verify with [`tests/nika/runtime/test_lab_ops.py`](../tests/nika/runtime/test_lab_ops.py) and [`tests/nika/telemetry/test_pingmesh.py`](../tests/nika/telemetry/test_pingmesh.py).

## Recovery

[Link detach](../tests/nika/failures/test_link.py) owns its holder as soon as creation returns, releases it on initialization failure (including first reload), preserves the original exception, and attaches any cleanup failure as a note.

Untimed failures confined to a disposable lab may omit `recover_fault` only when no shared or persistent state is modified. Timed events, deployment profile validation, and the [current registry check](../tests/nika/failures/test_recovery_lifecycle.py) require verified in-place recovery; the [scheduler](../src/nika/schedule.py) rejects timed failures without recovery, and closing a lab does not prove reversibility.

- Capture pre-mutation state in controller memory and invoke `recover_fault(params)` on the injecting instance in the same process. Keep the vendor `RouterFaultOps` instance that injected the fault when it records state for recovery. Undo only the failure's changes, return `verified=True` only after reading back restored state, report missing snapshots or failed restorations explicitly, and test repeated recovery, partial injection, and post-convergence health.
- Each ACL injection owns its host, rule handles, and snapshots, discards prior tracking before reading a new target, and rejects recovery on a different host without issuing commands. On SR Linux, choose and record CPM filter sequence numbers before committing drops so recovery succeeds even if a later peer reset fails. Native BGP and OSPF ACL injections capture config and original filter status before mutating, returning `verified=False` without applying stale snapshots if either read fails and keeping complete snapshots if acknowledgement is lost. Verify with [`tests/nika/failures/test_forwarding_recovery.py`](../tests/nika/failures/test_forwarding_recovery.py).
- FRR BGP hijack recovery compares saved and restored running configs in order, ignoring standalone `!` separators and change-window interface descriptions or reference prefix lists while failing on any changed routing rule. Verify with [`tests/nika/failures/test_frr_output_parsing.py`](../tests/nika/failures/test_frr_output_parsing.py).
- `MultiFault.recover_fault()` reverses attempted injections, stops at the first failed step, and retains that step and earlier steps for retry in snapshot order.

## Verification

[Missing P4 table entries](../tests/nika/failures/test_p4runtime_helpers.py) require a resolved target prefix, an otherwise populated live table, and absence of that prefix (missing intent or an empty table cannot confirm the fault).

Run [`tests/nika/failures/test_oracle_playbooks.py`](../tests/nika/failures/test_oracle_playbooks.py), [`tests/nika/failures/test_recovery_lifecycle.py`](../tests/nika/failures/test_recovery_lifecycle.py), and [`tests/nika/failures/test_failure_e2e.py`](../tests/nika/failures/test_failure_e2e.py) across affected deployment profiles, checking healthy baseline, injected artifact, independent symptom, restoration, and cleanup. Follow [failure-effect validation](scenario-validation.md#failure-effect-validation) for contract-aware checks.

## Public evidence

Every registered failure must have exactly one [reference row](failure-reference.md) and one entry in [failure-sources.json](failure-sources.json) matching its registry module and class, citing at least one direct source with the specific passage, supported mechanism or symptom, and any deployment or workload differences. Keep evidence out of agent-visible metadata.

Update the row and catalog together via [`scripts/failure_sources.py`](../scripts/failure_sources.py) and verify with [`tests/documentation/test_failure_sources.py`](../tests/documentation/test_failure_sources.py):

```shell
uv run python scripts/failure_sources.py --require-complete --write-docs
uv run python scripts/failure_sources.py --require-complete --format csv > failure-sources.csv
```
