# Scenario validation

This contract defines how scenarios declare capabilities, construct offline, start and clean up sessions, run healthy baselines and runtime services, and validate static Batfish or failure-effect contracts. Read [Network scenarios](../docs/operations/network-scenarios.md) to select and run scenarios.

## Two-layer healthy baseline

Every scenario uses a two-layer healthy baseline aligned with failure verification (`verify_fault` vs test-path `evaluate_symptom`):

| Layer | When | Scenario API | Purpose |
| --- | --- | --- | --- |
| Fast runtime | Default `nika env run` and benchmark startup (`nika.runtime_validation.depth: light`) | `startup_verify_lab()` | Bounded readiness: deployed nodes, control-plane convergence, minimal connectivity |
| Full behavioral | Opt-in `depth: full`, or tests via `evaluate_scenario` | `verify_lab()` | All documented healthy intents: services, isolation, ECMP, HTTP, contract intents |

`verify_lab_with_retry()` follows `nika.runtime_validation.depth`: `light` (default) polls `startup_verify_lab()` when defined and otherwise falls back to `verify_lab()`; `full` always polls `verify_lab()`. Production workflows do not import `evaluate_scenario`. Pre-deploy Batfish remains separate and off by default (`nika.static_validation.enabled`).

Base `isp_<topology>` scenarios and `min3clos` also build a design-time validation contract checked statically by Batfish on Kathara FRR and Containerlab SONiC. Static and runtime evidence stay separate because they answer different questions.

## Scenario authoring checklist

Follow these rules when adding or updating a scenario package under `src/nika/net_env/`:

1. **Declare `SCENARIOS` in `scenario.py`**: Export a tuple of import-safe [`NetEnvSpec`](../src/nika/net_env/scenario.py) records without loading backend libraries. Duplicate IDs and invalid declarations fail [scenario discovery](../src/nika/net_env/net_env_pool.py); entries sort by `catalog_order`, then package and declaration order. Verify with [`tests/nika/net_env/test_scenario_discovery.py`](../tests/nika/net_env/test_scenario_discovery.py).
2. **Set capability fields accurately on `NetEnvSpec`**: Declare `tags`, `supported_backends`, `backend_bindings`, `device_profiles`, `containerlab_device_profiles`, and `coverage_variants`. Declare scenario capabilities in `capabilities` (a `frozenset[str]` of constants from [`nika.net_env.capabilities`](../src/nika/net_env/capabilities.py), such as `CAP_LINUX_PMTU`, `CAP_K8S_IMAGE_CACHE`, `CAP_P4_GATEWAY`, or `CAP_BRANCH_OVERLAY`) and per-variant capabilities in `variant_capabilities` (`NetEnvSpec.effective_capabilities(config)` unions both). Declare scenario-local Dockerfiles in `image_dockerfiles` (mapping image references to Dockerfile paths relative to the `nika` package root, resolved with `pkg_path(...)`, such as `"net_env/isp/rpki/Dockerfile.routinator"`). Set operational fields when applicable: `vm_memory` and `vm_cpus` (Firecracker VM sizing overrides), `fixed_cluster` (Kubernetes/LLM clusters whose Dev/Test split isolation separates faulted resources rather than network variants), `session_metadata_params` (`scenario_params` keys excluded from constructor kwargs on session rebuild), `heavy_lab`, `licensed_images`, and `nominal_path_rtt_ms`. Scenarios with their own deployment rules override `resolve_task_options`, `resolve_start_options`, or `benchmark_variants`; labs expose capability adapters (`p4_gateway_capability`, `p4_fabric_capability`, `sdn_fabric_capability`, `branch_overlay_capability`, `isp_bgp_capability`, `web_tier_capability`, `k8s_cluster_capability`, `dhcp_capability`) and override `forwarding_frontend` or `cached_downloads` on `NetworkEnvBase`. Shared modules and concrete failures never import a concrete scenario package, scenario packages never import each other, and `net_env` never imports `failures` ([boundary test](../tests/ci/test_authoring_boundaries.py)).
3. **Keep construction offline-safe and use standard lifecycle hooks**: Constructing a [`NetworkEnvBase`](../src/nika/net_env/base.py) subclass, reading its inventory, and resolving validation profiles must not contact Docker. Supply a nonempty lab name before session registration, call `require_lab()` when an operation requires a Kathara lab, and call `get_runtime()` inside lab checks to obtain the bound `LabRuntime`. Override the standard `NetworkEnvBase` lifecycle hooks instead of private helpers: `prepare_runtime_files()` (idempotent host-side file staging called before `lab_exists()` and `deploy()`), `on_deployed()` (post-deploy setup before readiness verification, such as client-host synchronization), and `startup_verify_lab()` (fast readiness check, defaulting to `verify_lab()`). Kubernetes scenarios inherit [`K8sLabBase`](../src/nika/net_env/utils/k8s_base.py) for k3s image caching and preloading.
4. **Separate startup readiness from full verification**: Implement `startup_verify_lab()` for bounded startup readiness and `verify_lab()` for full behavioral intents, returning `build_lab_verify_result(scenario_name=..., verified=all(checks.values()), checks=checks, details=...)` with stable boolean `checks`. Keep topology-specific probe paths on the scenario via `default_probe_path` and `host_probe_path` (verified by [`tests/nika/validation/test_path_probes.py`](../tests/nika/validation/test_path_probes.py)).
5. **Use `nika.probes` for low-level checks and batched collection**: Import probe helpers from [`nika.probes`](../src/nika/probes/__init__.py) and [`nika.probes.collection`](../src/nika/probes/collection.py) (`VerifyCommand`, `VerifyCollection`, `collect_verify_commands`).
6. **Declare install-time images and local assets**: Set `DEFAULT_HOST_IMAGES` on the scenario class when the default lab uses a fixed host image set so the [installer](../src/nika/workflows/setup/images.py) discovers them without constructing a lab; leave empty to inspect the default deployment. Declare scenario-dedicated image repository prefixes safe to prune in `OWNED_IMAGE_REPO_PREFIXES`, declare scenario-local Dockerfiles in `NetEnvSpec.image_dockerfiles`, and keep scenario-specific assets (keys, daemon configs, client-host helpers) inside the scenario package. Keep k3s workload images on `K8sLabBase.K8S_WORKLOAD_IMAGES` and verify against [`tests/nika/net_env/test_docker_images.py`](../tests/nika/net_env/test_docker_images.py).

## Offline scenario construction

The [Kathara runtime](../src/nika/runtime/kathara/runtime.py) acquires its manager only when starting a lab. [Startup](../src/nika/execution/env_start.py) queries the lab inventory even with a cached manager before creating session files or registering the lab so an unreachable Docker daemon leaves no session behind. Verify with [`tests/nika/workflows/test_env_start_cleanup.py`](../tests/nika/workflows/test_env_start_cleanup.py).

For base ISP topologies on Kathara FRR, [offline routing validation](../src/nika/net_env/isp/validation/experiments.py) derives the same routing plan, BGP plan, and stub assignments as the deployed environment without materializing a lab or copying startup files. Verify with [`tests/nika/validation/test_benchmark_routing.py`](../tests/nika/validation/test_benchmark_routing.py).

[Capacity checks](../src/nika/net_env/isp/capacity.py) may read only the node block of a packaged SNDlib topology, and GraphML counts reflect the retained connected component. [Full topology imports](../src/nika/topology/catalog.py) reject nonfinite numeric fields and isolate caller metadata edits from cached records. Verify with [`tests/nika/topology/test_sndlib_import.py`](../tests/nika/topology/test_sndlib_import.py).

### Exported metrics

[Telemetry checks](../tests/nika/telemetry/) exercise the Python exporter scripts installed on devices and collectors against representative CLI and gNMI output, verifying metric names, labels, counter values, and hidden management interfaces. Device exporters bind to the management interface, collector exporters bind to the collector address, and textfile exporters replace output atomically after a complete scrape.

## Validation flow and artifacts

Scenario construction derives topology, addressing, routing, endpoints, and policy from design inputs. A scenario implementing `get_validation_contract()` builds concrete expected intents from those inputs, never from generated configs, probe outputs, or runtime forwarding state:

```text
design inputs -> configuration generation -> deployed network -> runtime verification
             -> validation contract      -> Batfish verification (when supported)
```

`nika env run` deploys the lab, polls verification until it passes or times out, and logs checks to the session log. Contract-bearing scenarios write `validation-contract.json` before deployment; with `--static-validation`, supported runs execute Batfish before deployment and fail startup when any supported required intent fails or errors.

### Session lifecycle, registration, and cleanup

Session cleanup ([`execution/session_close.py`](../src/nika/execution/session_close.py)) may delete lab workdirs only directly under `runtime/kathara/` or the private Containerlab root, requiring recorded lab name and backend to match that directory and parent. Never follow symlinks or delete a results tree, any directory containing a trial or session `run.json`, or unrelated host state (auth, monitoring, locks, benchmark progress, TUI history). Verify with [`tests/nika/workflows/test_session_close.py`](../tests/nika/workflows/test_session_close.py).

[Local startup](../src/nika/execution/env_start.py) atomically claims a free session ID and registers the session before writing validation artifacts or deploying the lab, so a second start never overwrites an active session. Callers close a session only after startup returns; startup owns rollback on failure (discarding only its own partial record and newly created lab directory if registration fails, and cleaning up on later errors with terminal status `error` or `aborted`). A repeated close still cleans leftover resources while preserving an existing `error` or `aborted` status and end time in `run.json` and the session index (reusing saved results only for a matching session and agent handle). Partial deployments still tear down when leftover resources or a recorded Containerlab topology exist; a failed teardown keeps the session and runtime directory for retry, whereas an unwritable results directory still releases the runtime record after teardown, and secondary diagnostic errors never mask the original exception. Verify with [`tests/nika/workflows/test_env_start_cleanup.py`](../tests/nika/workflows/test_env_start_cleanup.py).

A lab helper owns the anonymous volumes created from its image. Remove them with the helper on recovery, failed startup and lab teardown. Leave named volumes, bind mounts and other labs’ resources intact. Verify with the [shared runtime tests](../tests/nika/runtime/test_runtime_shared.py), which check that a helper is removed with its anonymous volumes and that a missing lab name removes no helper.

A [Containerlab teardown](../src/nika/runtime/containerlab/runtime.py) must attempt `clab destroy` even if the runner cannot inspect the lab’s network namespace links. If the command fails or leaves nodes behind and permissions prevent checking their links, finish removing owned containers and report the cleanup error. Retain the exact unverified names in the lab work directory until a retry confirms their absence. A name alone never authorizes unlinking. Verify both command outcomes, the stopped-node fallback and retries after reopening the session in the [runtime tests](../tests/nika/runtime/test_clab_runtime.py).

Concurrent workers opening an empty [session index](../src/nika/utils/session_index.py) preserve every distinct session, retry transient SQLite WAL contention within the connection timeout, preserve omitted fields (including creation time) on partial updates, and count each failure increment once even on concurrent first writes. Verify with [`tests/nika/runtime/test_session_index.py`](../tests/nika/runtime/test_session_index.py) and [`tests/benchmark/test_engine_service.py`](../tests/benchmark/test_engine_service.py).

| Artifact | Written when | Contents |
| --- | --- | --- |
| `validation-contract.json` | Scenario returns a contract | Healthy design baseline and sorted concrete intents |
| `validation-results.json` | Runtime verifier returns a contract report | Per-intent runtime evidence |
| `batfish-validation.json` | Supported static validation runs | Batfish result, coverage, sanity checks, versions, snapshot identity |
| `batfish-snapshot/` | Supported static validation runs | Router inputs, host models, and Layer 1 topology |
| `batfish-snapshot-metadata.json` | Supported static validation runs | Contract ID, topology, object counts, snapshot format |
| `batfish-validation-faulty.json` | Failure-effect validation checks a faulty snapshot | Static result after injection |
| `validation-results-faulty.json` | Failure-effect validation checks a live contract lab | Runtime result after injection |

Every [`ValidationReport`](../src/nika/net_env/contract.py) must contain exactly one result per declared intent (including optional ones) from the named verifier; optional failures do not fail the report, while missing, duplicate, unknown, or mixed-verifier results invalidate it. Verify with [`tests/nika/net_env/test_validation_contract.py`](../tests/nika/net_env/test_validation_contract.py). Scenarios without a contract return `{verified, checks, details}` as a startup gate without writing a `ValidationReport`.

## Runtime observation collection and services

To keep verification bounded as topologies grow, batch independent observations with [`nika.probes.collection`](../src/nika/probes/collection.py) (`VerifyCommand`, `VerifyCollection`, `collect_verify_commands`), collecting once per node and phase:

```python
from nika.probes.collection import VerifyCommand, collect_verify_commands

observations = collect_verify_commands(
    runtime,
    [VerifyCommand("client", "ip -4 -o addr show dev eth0", timeout=10)],
)
output = observations.exec("client", "ip -4 -o addr show dev eth0")
```

Collection deduplicates identical `(node, command)` pairs within a phase, bounds concurrency to 8 nodes and 8 commands per node, preserves per-command timeout/output/exit/duration, never executes missing commands lazily from readers, and attaches evidence via `observations.finish(result)` (failing required verification on required errors while keeping optional errors non-gating). Re-collect after any state transition (Kubernetes VIP sync, P4 counters, INT probes, FRR/RPKI recovery) and never cache results across verification calls.

### Packet capture

The [capture manager](../src/nika/service/packet_capture/manager.py) returns a capture ID only after the writer is ready and metadata is readable on the node. Recheck for a nonempty capture file after polling stops so a short capture finishing between checks succeeds; an empty or missing file at the deadline fails startup. A failed start stops its writer, discards only its own files, and preserves the original error if rollback fails. A positive duration below one second must never disable the time limit. On stop, verify writer ownership before signalling (including `tcpdump` under a timeout wrapper), leave the capture retryable on stop errors, and treat a missing capture file as an error even when zero packets would have been valid. Verify both writers in a real lab with [`tests/nika/service/test_packet_capture.py`](../tests/nika/service/test_packet_capture.py).

### Web traffic workload

[Web traffic](../src/nika/traffic/web_access.py) targets the selected Kathara session and sends one batch per selected page from each client. A timeout or nonzero command exit fails the run without replaying the batch, while an HTTP error from the service counts as a response in the requested workload. Verify client and session selection with [`tests/nika/cli/test_cli_smoke.py`](../tests/nika/cli/test_cli_smoke.py) and inside a real lab.

## Scenario coverage

| Scenario | Backend | Healthy intent | Batfish static validation | Runtime verifier |
| --- | --- | --- | --- | --- |
| `dc_clos` | Kathara or Containerlab (`nokia_srlinux`, `sonic`) | eBGP Clos fabric with DNS and HTTP services |  | [`dc_clos/verify.py`](../src/nika/net_env/dc_clos/verify.py) |
| `campus_lan` | Kathara | Multi-area OSPF campus with DHCP services |  | [`campus_lan/verify.py`](../src/nika/net_env/campus_lan/verify.py) |
| `enterprise_branch` | Kathara | WireGuard and BGP overlay with VRF isolation |  | [`enterprise_branch/verify.py`](../src/nika/net_env/enterprise_branch/verify.py) |
| `sdn_l3_clos` | Kathara | ONOS-controlled OVS L3 Clos and ECMP |  | [`sdn_l3_clos/verify.py`](../src/nika/net_env/sdn_l3_clos/verify.py) |
| `p4_dc_fabric` | Kathara | P4Runtime-programmed Clos forwarding and ECMP |  | [`p4_dc_fabric/verify.py`](../src/nika/net_env/p4_dc_fabric/verify.py) |
| `p4_dc_gateway` | Kathara | P4 gateway-spine-leaf service path and complete INT-MD telemetry |  | [`p4_dc_gateway/verify.py`](../src/nika/net_env/p4_dc_gateway/verify.py) |
| `isp_<topology>` | Kathara or Containerlab | SNDlib or Topology Zoo IGP/BGP forwarding, adjacency, and policy | Kathara FRR; Containerlab SONiC | [`kathara/verify.py`](../src/nika/net_env/isp/kathara/verify.py), [FRR intents](../src/nika/net_env/frr_validation.py), [`containerlab/verify.py`](../src/nika/net_env/isp/containerlab/verify.py) |
| `min3clos` | Containerlab | SR Linux or SONiC eBGP Clos client connectivity | SONiC | [`min3clos/verify.py`](../src/nika/net_env/min3clos/verify.py) |
| `k8s_lab` | Kathara | BGP fat-tree and k3s Word application |  | [`k8s_lab/verify.py`](../src/nika/net_env/k8s_lab/verify.py) |
| `llmd_lab` | Kathara | L2 k3s inference cluster and gateway API |  | [`llmd_lab/verify.py`](../src/nika/net_env/llmd_lab/verify.py) |

## Runtime validation by scenario

Each row below defines a required runtime check or generated family of checks. NIKA accepts a scenario only when every required check passes.

### `dc_clos`

Readiness verifies every declared node, planned eBGP peer, and client address; full verification adds DNS and named HTTP delivery from every client, using native router queries for mixed IOS XR or RouterOS profiles ([Data-center Clos](../docs/operations/network-scenarios.md#data-center-clos-scenario)).

| Target | Measurement | Expected result |
| --- | --- | --- |
| Every declared node | Compare expected names with `runtime.list_nodes()` | Every node is deployed |
| Every router and planned peer | Parse the router's BGP summary | Every planned peer is established |
| Every client | Inspect `eth0` IPv4 address | Declared rack address is present |
| Every client to declared DNS servers | Ping and query declared service names | Reply and expected DNS answer |
| Every client to named web services | Request URLs such as `http://web-2.fabric` | HTTP `200` |

### `campus_lan`

Hierarchical multi-area OSPF campus with cross-branch routing, DHCP relay, DNS, HTTP, and a load-balanced service.

| Target | Measurement | Expected result |
| --- | --- | --- |
| `router_core_1` | Query OSPF process and neighbors; read `eth0` state | Routing process exists, at least two `Full` neighbors, link is `up` |
| Workload distribution router | Inspect `br0` IPv4 address | `10.1.1.1` present |
| `pc_1_1_1_1` | Inspect IPv4 address and default route | IPv4 present and default route via `10.1.1.1` |
| Probe host to gateway, peer, and DNS | ICMP ping | Reply from every target |
| `dns_server` and probe host | Check `named`; resolve `web0.local` | `named` active; answer includes `10.200.0.3` |
| Probe and peer hosts | Request `web0.local` and `web3.local` | HTTP `200` |
| DHCP attachment | Inspect lease; check DHCP server and relay | Address in configured range; server and relay running |
| Load-balanced service | Check Web service and NGINX; resolve and request `web99.local` | Services running, DNS resolves, HTTP `200` |

### `enterprise_branch`

Dual-provider WireGuard and eBGP overlay connecting HQ, DC2, and branches while isolating GUEST and IOT VRFs from CORP/SERVER traffic and enforcing overlay EF/BE QoS classes.

At `light` depth, require all nodes, the HQ CORP host address, the HQ edge routing process and established BGP sessions at both ends of every overlay tunnel. Each branch must learn both HQ CORP and SERVER prefixes through BGP and install each route through the peers with the highest permitted local preference. Apply solved `import_preferences` before choosing those peers. Verify that each branch CORP host can ping the HQ server.

At `full` depth, run the checks below. They verify route presence without repeating the startup check for the preferred next hop. See the [startup and verification tests](../tests/nika/net_env/test_kathara_verify.py).

| Target | Measurement | Expected result |
| --- | --- | --- |
| All nodes and business hosts from `TopoSpec` | Compare deployed names; inspect host IPv4 addresses | Every node exists; designed addresses present |
| Every site edge | List VRF devices | Designed CORP, SERVER, GUEST, and IOT VRFs exist |
| Each WireGuard tunnel | Bidirectional underlay ping; `wg show` | Both pings reply; non-empty WireGuard state |
| Each tunnel endpoint | `show bgp summary` | Every designed BGP peer established |
| Every branch edge | Overlay BGP and CORP VRF RIB | HQ CORP and SERVER prefixes present |
| Local-only VRFs | BGP and VRF RIBs | Local-only prefixes absent from CORP; remote CORP/SERVER absent from local-only VRFs |
| Branch, HQ, and DC2 CORP hosts | ICMP and HTTP probes | Required pings reply; HQ SERVER HTTP `200` |
| Branch-pair CORP hosts | Ping and `ip route get` | Ping replies; route uses `wg*` or `172.30.*` next hop |
| Provider routers | Kernel and FRR routes | No enterprise prefix leaked |
| GUEST/IOT hosts | Ping remote and same-site CORP hosts | No reply |
| Every WireGuard interface | `tc qdisc` and `tc class` | HTB qdisc, classes `1:10` and `1:20`, and designed rate present |
| Backup and dual-homed spoke sessions | BGP summary and HQ CORP prefix query | Backup peers established. FRR lists the primary tunnel address among advertised paths. RouterOS lists it among active routes. |

### `sdn_l3_clos`

ONOS-controlled OVS L3 Clos using SELECT groups for ECMP (no bridge learning or STP).

| Target | Measurement | Expected result |
| --- | --- | --- |
| ONOS, fabric manager, switches, endpoints | Compare expected names with deployed nodes | Every expected node exists |
| `onos` | `eth0` state and Java/ONOS process | Link `up`; process running |
| Sampled leaves and spines | `ovs-vsctl show` | OVS state returned |
| ONOS topology snapshot | Compare available OpenFlow device IDs and links | All expected IDs available; sufficient links |
| Sampled OVS switches | Flows, bridge state, and groups | Virtual MAC matches; no `NORMAL` or enabled RSTP; sufficient SELECT buckets |
| Sampled leaves and spines | Compare expected rules with OVS flows/groups | IPv4 flows present; leaves have required groups |
| Representative client and remote Web endpoint | ICMP ping and HTTP request | Ping replies; HTTP `200` |
| Sampled endpoints | IPv4 address and default route | Designed IPv4 and gateway present |

### `p4_dc_fabric`

P4Runtime-programmed BMv2 Clos fabric with gateway ARP entries and multipath ECMP.

| Target | Measurement | Expected result |
| --- | --- | --- |
| Fabric manager, spines/leaves, endpoints | Compare expected names with deployed nodes | Every expected node exists |
| Sampled leaves and spine | BMv2 gRPC query | Every sampled switch responds |
| Modeled devices and interfaces | Out-of-band probes and interface state | Probes succeed; expected interfaces `up` |
| Fabric manager | Load saved forwarding intent | Switch entries present |
| P4Runtime read-back | Compare tables and pipeline against intent | Zero mismatch |
| Same-rack, cross-rack, and multi-rack pairs | ICMP ping | Every probe replies |
| Representative cross-rack client and Web endpoint | HTTP request | HTTP `200` |
| Sampled cross-rack flow and spine counters | Send probes and compare ingress counters | At least two spine counters increase |
| Sampled endpoints | IPv4 address and gateway neighbor | Designed IPv4 and virtual-router MAC present |

### `p4_dc_gateway`

Programmable gateway-spine-leaf service fabric with P4Runtime control plane and INT-MD telemetry collector.

| Target | Measurement | Expected result |
| --- | --- | --- |
| Gateways, spines, leaves, endpoints, `fabric_mgr`, `collector` | Compare expected names with deployed nodes | Every expected node exists |
| Every modeled fabric switch | `simple_switch_grpc` process check | Running on every switch |
| Fabric manager and switches | P4Runtime manager `read` | Returns every modeled switch, pipeline ready, zero mismatch, non-empty LPM/groups/members |
| Every modeled client and Web URL | HTTP request | HTTP `200` |
| `collector` | `python3` process check | Running |
| First client to first HTTP service own address (non-VIP) and `collector` | TCP/80 connection then read `/var/lib/int-collector/int_reports.jsonl` | Matching record with flow/packet IDs, positive timestamp, `trace_complete=true`, at least 3 hops covering gateway/spine/leaf, each with switch name/ID, ingress/egress ports, latency, and queue occupancy |

### `isp_<topology>`

Offline [Containerlab ISP inventory](../src/nika/net_env/isp/containerlab/lab.py) derives nodes and physical links without Docker or management addressing, preserves agent-visible link order, keeps customer attachments in inventory even when omitted from the agent brief, and prefers a materialized topology file when present. Verify with [`tests/nika/net_env/test_lab_neutral_names.py`](../tests/nika/net_env/test_lab_neutral_names.py) and [`tests/nika/net_env/isp/test_isp_agent_brief.py`](../tests/nika/net_env/isp/test_isp_agent_brief.py).

Each `isp_<topology>` deploys an SNDlib or Topology Zoo graph with IS-IS or OSPF, optional BGP, deterministic edge traffic attachments, and named RPKI/RTBH specials (`isp_abilene_ebgp_rpki`, `isp_geant_ebgp_rpki`, `isp_abilene_ebgp_rtbh`, `isp_dfn-bwin_ebgp_rtbh`). Startup and full verification share the same deployment inventory; full verification adds FIB and traffic coverage. The [FRR intent evaluator](../src/nika/net_env/frr_validation.py) consumes collected observations once per report, rejects empty sources before scheduling probes, and isolates malformed intents (verified by [`tests/nika/net_env/isp/test_isp_contract.py`](../tests/nika/net_env/isp/test_isp_contract.py)).

| Target | Measurement | Expected result |
| --- | --- | --- |
| All planned routers and hosts | Compare planned names with deployed nodes | Every planned node exists |
| Every active IGP link | IS-IS or OSPF neighbor state | Each planned adjacency is `Up` or `Full` |
| Planned loopbacks and addresses | Ping component loopbacks from representative source; check addresses | Required pings reply; inventory addresses present |
| All ordered router-to-loopback pairs (full) | Longest-prefix traversal of observed FIB branches (Linux main/local on FRR; programmed `default` routes on SR Linux) | `fib_all_pairs_reachable` and `fib_shortest_paths` pass for every installed branch |
| Selected traffic stubs (first/last per IGP component, contract endpoints, RTBH observer) | Host address, gateway ping, remote stub ping (`details.host_coverage` records coverage) | Address present; both pings reply |
| Planned BGP sessions and prefixes | BGP neighbor and route state | Peers established; originated and observer prefixes present |
| Kathara FRR BGP and RPKI specials | BGP table and RTR/RPKI state | Denied infrastructure prefixes and RPKI leaks absent; RTR connected |
| Kathara contract intents | ICMP/TCP/UDP probes, traceroute waypoints, BGP/OSPF adjacency checks | Required intents pass; `ValidationReport.status == "passed"` |

### `min3clos`

Five-node SR Linux or SONiC eBGP Clos connecting two clients.

| Target | Measurement | Expected result |
| --- | --- | --- |
| `leaf1`, `leaf2`, `spine1`, `client1`, `client2` | Compare expected names with deployed nodes | Every node exists |
| Expected leaf and client interfaces | Read interface operstate | Every checked interface is `up` |
| `leaf1`, `leaf2` | Parse BGP neighbors | Required neighbors established |
| `client1`, `client2` | Ping default gateways and each other | All probes reply |

### `k8s_lab`

Scalable k3s cluster (`s`/`m`/`l`, default `m`, with 4/6/9 k3s nodes: `controller` plus 3/5/8 workers) over an FRR BGP fat-tree exposing the Word and Weather apps via a MetalLB ingress VIP.

| Target | Measurement | Expected result |
| --- | --- | --- |
| Controller, workers for the selected size, and `client` | Compare expected names with deployed nodes | Every node exists |
| `controller` | `eth0` IPv4 address | `201.1.1.2` present |
| `client` to `controller` (startup) and to every k3s node in `addresses` (full) | Three-packet ICMP ping (`client` to `controller`) and mesh ping (full) | All checked targets reply |
| Controller Kubernetes API | `kubectl get nodes --no-headers` | `ready_nodes == len(addresses)` (4, 6, or 9 `Ready` nodes) |
| `word-ns` and `weather-ns` namespaces | `kubectl get ns ... -o jsonpath={.status.phase}` | Both namespaces `Active` |
| Ingress controller service | Load-balancer ingress IP | Begins with `101.` |
| Fabric BGP routers in `_FABRIC_BGP_PEERS` (full) | FRR BGP summary | Every planned fabric peer established |
| `client` to Word and Weather apps | Request live ingress VIP `/word` and `/weather` | HTTP `200` for both |

### `llmd_lab`

Scalable k3s L2 inference cluster (`s`/`m`/`l`, default `m`, with 4/6/9 k3s nodes: `controller` plus 3/5/8 workers) with MetalLB, AgentGateway, and the `llm-d` models endpoint.

| Target | Measurement | Expected result |
| --- | --- | --- |
| Controller, workers for the selected size, and `client` | Compare expected names with deployed nodes | Every node exists |
| `controller` and `client` | `eth0` IPv4 addresses | `200.0.0.1` present (startup); `200.0.0.7` on `client` (full) |
| `client` to `controller` (startup) and to every k3s node in `addresses` (full) | Three-packet ICMP ping (`client` to `controller`) and mesh ping (full) | All checked targets reply |
| Controller Kubernetes API | `kubectl get nodes --no-headers` | `ready_nodes == len(addresses)` (4, 6, or 9 `Ready` nodes) |
| `metallb-system`, `agentgateway-system`, and `llm-d` | Namespace phase and pod status (`metallb-system` at startup; all three serving namespaces in full) | `llm-d` `Active` and serving pods `Running` / ready |
| `llm-d` Gateway | `status.addresses[0].value` | Begins with `200.0.0.` |
| `client` to models API | Request live Gateway VIP `/v1/models` | HTTP `200` |

## Batfish static validation

Batfish static validation applies to `isp_<topology>` on Kathara FRR and to `isp_<topology>` and `min3clos` on Containerlab SONiC (`nika.static_validation.enabled: true` or `--static-validation`; builds the pinned image from `scripts/batfish` on first run, including the [FRR next-hop correction](../scripts/batfish/frr-next-hop-self.patch)):

```shell
uv sync --extra batfish
uv run nika env run isp_abilene --igp ospf --static-validation
uv run nika env run min3clos --device-profile sonic --static-validation
```

The `min3clos` contract requires its four eBGP sessions, both leaf-to-spine OSPF adjacencies, and ICMP between the two leaf client gateways.

[`snapshot.py`](../src/nika/validation/batfish/snapshot.py) writes exact deployed FRR configs into Batfish's concatenated Cumulus layout plus traffic hosts and `batfish/layer1_topology.json`, applying FRR syntax normalization (converting interface-level OSPF passive statements to router-level passive entries and rejecting ambiguous mixed syntax) on a private copy without mutating the deployed files. [`compiler.py`](../src/nika/validation/batfish/compiler.py) compiles supported intents into counterexample searches (`reachability`, `isolation`, `waypoint`, BGP/OSPF `adjacency`) and checks parse warnings, undefined references, duplicate BGP/OSPF router IDs, and forwarding loops. Uncompileable intents record `unsupported` in coverage. Only warnings listed in `ACCEPTED_PARSE_WARNINGS` of [`client.py`](../src/nika/validation/batfish/client.py) are ignored (including per-neighbor community-send controls, RFC 8212 eBGP policy, and `no bgp network import-check`, which require native execution to verify).

Batfish does not model FRR `match rpki invalid` (RPKI ISP runs validate adjacency intents statically while flow and waypoint intents stay `unsupported`), and cannot parse SR Linux, RouterOS, or FRR IS-IS directly.

### SONiC snapshots

[`sonic.py`](../src/nika/validation/batfish/sonic.py) writes each SONiC router's deployed `config_db.json` and `frr.conf` under `sonic_configs/<router>/` plus ISP hosts and Layer 1 topology under SONiC port names (`interface_aliases` maps design names like `eth0`/`lo` to SONiC ports).

| Construct | Static model limit |
| --- | --- |
| OSPFv2, BGP, prefix lists, route maps, loopbacks | Parsed natively from deployed files |
| IS-IS as sole IGP | FRR design projected to IOS XR (same as Kathara FRR IS-IS) |
| Mixed OSPF and IS-IS (`min3clos`) | Temporary copy strips independent Level-2 IS-IS (rejecting IS-IS redistribution or unknown IS-IS commands); IS-IS adjacency intents stay `unsupported` and forwarding follows OSPF only |
| IPv6 addresses and routing | Not modeled |
| OSPF interface cost | Must be configured explicitly (Batfish lacks SONiC port bandwidths) |
| OSPF `non-broadcast` and `neighbor ... poll-interval` | Ignored by parser (modeled as broadcast; same for Kathara FRR) |
| SONiC zebra/FPM statements, `no bgp network import-check` | Ignored by parser; do not select routes |

## Validation contract schema

[`contract.py`](../src/nika/net_env/contract.py) defines strict Pydantic models (`extra="forbid"`) for `ValidationContract`, `ValidationIntent`, `NetworkEntity`, `TrafficSelector` (TCP/UDP require destination port), `PathConstraint`, `AdjacencyExpectation`, `ValidationResult`, and `ValidationReport`.

| Property | Expected state | Required fields |
| --- | --- | --- |
| `reachability` | `reachable` | `source`, `destination`, `traffic` |
| `isolation` | `unreachable` | `source`, `destination`, `traffic` |
| `waypoint` | `path_compliant` | `source`, `destination`, `traffic`, `path` |
| `adjacency` | `established` | `adjacency` |

Resolve `EntitySelector` groups through `SelectorCatalog` into concrete `NetworkEntity` values sorted by stable ID with no timestamps or runtime IDs. `required` failures fail startup; `optional` failures stay recorded without failing the aggregate report.

## Failure-effect validation

Failure-effect validation compares the healthy contract against the lab after a real injection (off by default via `nika.runtime_validation.failure_effect: false`). When enabled, injection supplies post-injection FRR configuration to the faulty Batfish snapshot without synthesizing fault config.

| Status | Meaning |
| --- | --- |
| `PASS` | Static and runtime validation observed every declared change and preserved property |
| `FAIL` | Healthy baseline failed, an expected change did not happen, or a preserved property broke |
| `STATIC_RUNTIME_MISMATCH` | Static and runtime validation disagreed |
| `UNSUPPORTED` | Failure lacks declared effect or required verifier report |

## Verification

Run contract and offline validation tests before Docker-backed integration tests:

```shell
uv run pytest -q tests/nika/net_env/test_validation_contract.py tests/nika/net_env/isp/test_isp_contract.py
uv run pytest -q tests/nika/validation -k 'not live'
```
