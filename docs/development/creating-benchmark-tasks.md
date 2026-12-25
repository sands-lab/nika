# Create benchmark tasks

This guide is for NIKA contributors who add a network environment, injectable failure, traffic source, or benchmark task. It follows the runtime and registry contracts used by the current implementation.

Core contracts: [`NetworkEnvBase`](../../src/nika/net_env/base.py), [`ProblemBase`](../../src/nika/problems/base.py), and the [`benchmark` workflows](../../src/nika/workflows/benchmark/).

## Understand the task model

A benchmark task combines:

- a network scenario from `src/nika/net_env/`
- a network incident defined by registered failures and their injection parameters, or a healthy baseline
- optional traffic generated before or during troubleshooting
- an agent run and evaluation output under `results/{session_id}/`

Static tasks use top-level `problem` or `problems` and `inject`; `problem: healthy` selects a healthy baseline. Scheduled tasks declare failures and their parameters inside `schedule.events` and omit top-level `problem`, `problems`, and `inject`. The two forms cannot be combined. See [Incident scheduling](../benchmarks/scheduling.md) for complete task files and timing rules.

The standalone session pipeline is:

```shell
nika env run <scenario> [-s s|m|l]
nika failure inject <problem> [--set key=value ...]
nika failure inject <problem-a> <problem-b> [--set problem-a.field=value ...]
nika traffic run <type> ...
nika agent run -a <agent> ...
nika session close -y
nika eval metrics
```

For benchmark automation, `nika benchmark run` performs environment deployment, fault injection, agent run, close, and evaluation for each task.

## Add a network scenario

Network environments implement `NetworkEnvBase` and bind to Kathara or Containerlab through the runtime layer. Read the [network scenario reference](../operations/network-scenarios.md) before adding another scenario ID; an existing parameterized scenario may already cover the topology.

1. Add a single-backend lab under `src/nika/net_env/<scenario>/`. Only multi-backend scenarios use backend subdirectories, such as `src/nika/net_env/isp/kathara/` and `src/nika/net_env/isp/containerlab/`. Shared backend helpers belong in `src/nika/net_env/utils/kathara/` or `src/nika/net_env/utils/containerlab/`.
2. Implement a class that sets `LAB_NAME`, initializes the backend lab/topology, and sets `self.name` and `self.desc`. Declare each machine's role with `declare_machine()` before `load_machines()` builds the host and router lists.
3. If the scenario has sizes, accept `topo_size` in `__init__` and declare the supported sizes in `NetEnvSpec.topo_size`.
4. Add import-safe metadata and a lazy module/class binding to `src/nika/net_env/net_env_pool.py`.
5. Reference images by a pinned name: `nika_image("<name>")` for local `nika/*` builds (tagged with the benchmark version), and a `repo:tag@sha256:<digest>` reference for upstream images. Never use a floating tag such as `latest` on its own.

Minimal shape:

```python
from Kathara.model.Lab import Lab
from Kathara.manager.Kathara import Kathara

from nika.net_env.base import NetworkEnvBase
from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
from nika.runtime.spec import NodeRole


class MyScenario(NetworkEnvBase):
    LAB_NAME = "my_scenario"

    def __init__(self, topo_size: str = "s"):
        super().__init__()
        self.name = self.LAB_NAME
        self.desc = "Short operator-facing description."
        self.instance = Kathara.get_instance()
        self.lab = Lab(self.name)

        pc1 = self.lab.new_machine("pc1", image=nika_image("base"))
        pc2 = self.lab.new_machine("pc2", image=nika_image("base"))
        self.lab.connect_machine_to_link(pc1.name, "A")
        self.lab.connect_machine_to_link(pc2.name, "A")

        self.declare_machine(pc1.name, role=NodeRole.HOST)
        self.declare_machine(pc2.name, role=NodeRole.HOST)
        self.load_machines()
```

If a host represents a machine the operator would monitor, such as a server in a data center rack, declare the `node_metrics` capability so that telemetry collects its [Prometheus metrics](../operations/network-scenarios.md#which-devices-export-prometheus-metrics). Replace the host's declaration:

```python
self.declare_machine(pc1.name, role=NodeRole.HOST, capabilities=("linux", "node_metrics"))
```

The host's image must also provide `prometheus-node-exporter`, `socat`, and an iproute2 `ip` with VRF support on `PATH`; `nika/base` provides all three. On Containerlab, the host also needs a management path that NIKA supports, an explicit `mgmt-ipv4` or `network-mode: none` in its topology entry (see the [management network](../operations/network-scenarios.md#management-network)), and the machine running NIKA needs `gnmic`, which [`./scripts/install.sh`](../operations/installation.md) installs.

Register metadata without importing the backend package:

```python
"my_scenario": NetEnvSpec(
    lab_name="my_scenario",
    module="nika.net_env.my_scenario.lab",
    class_name="MyScenario",
    tags=("link", "icmp", "pc"),
    supported_backends=("kathara",),
    topo_size=["s", "m", "l"],
),
```

For a scenario with more than one backend, set `backend_bindings` to one `BackendEnvBinding` per backend. Keep the scenario ID and backend-neutral semantics the same across bindings.

`NetEnvSpec` is the only place for scenario metadata; do not repeat `TAGS` or `TOPO_SIZE` on the class or add the scenario name to framework lists. Optional spec fields:

- `family`: release split-coverage family (defaults to the scenario ID).
- `heavy_lab`: host-shared heavy lab that the benchmark runner schedules exclusively.
- `benchmark_excluded`: keep the scenario out of the generated candidate pool.
- `coverage_major`: list the scenario as major in pool audits and coverage reports.
- `licensed_images`: images need a licensed vendor download (`install.sh --with-vendor-images`).
- `k8s_image_cache`: cache workload images on the host and load them into k3s.

Scenario-specific target knowledge stays on the lab class:

- `target_roles()` returns role → node lists (`hosts`, `routers`, `web`, `attacker_pool`, `access_routers`, `bgp_originators`, and the optional `edges` / `l2_endpoints`). Override it when the generic inventory is too broad, for example to exclude guest hosts or spine routers.
- `default_probe_path()` returns the scenario's default `ProbePath` (probe source host, destination, URLs) used by injection helpers and symptom tests.

Verify discovery and deployment:

```shell
uv run nika env list
uv run nika env run my_scenario -s s
uv run nika session inspect
uv run nika session close -y
```

If the scenario declares `node_metrics` hosts, deploy with `--telemetry prometheus` instead and ask the collector which devices it scrapes:

```shell
uv run nika env run my_scenario -s s --telemetry prometheus
uv run nika exec telemetry_collector "curl -s http://127.0.0.1:9090/api/v1/query --data-urlencode 'query=up{job=\"node\"}'"
uv run nika session close -y
```

Each entry in `data.result` is one scrape target: `metric.node` names the device and `value[1]` is `"1"` when the last scrape succeeded and `"0"` when it failed. A host without `node_metrics` has no entry. In this example, with `node_metrics` on `pc1` only, `pc1` appears with `"1"` and `pc2` does not appear. If `pc1` is missing, open `nika.jsonl` in the session's results directory (by default `results/<session_id>/nika.jsonl`) and find the `telemetry_configured` event whose `data.kind` is `prometheus`. If its `data.unconfigured` list names `pc1`, NIKA could not configure an exporter there; check the image requirements and, on Containerlab, the management path above.

Each SNDlib graph is its own scenario ID (`isp_abilene`, `isp_france`, …). Base ISP scenarios omit `-s` and still accept protocol flags. Kathara (FRR) and Containerlab (Nokia SR Linux) share the same IDs. RPKI and RTBH are named specials only:

```shell
uv run nika env run isp_abilene --igp isis
uv run nika env run isp_abilene --bgp-mode ibgp_rr
uv run nika env run isp_abilene --bgp-mode ebgp
uv run nika env run isp_france --backend containerlab --device-profile nokia_srlinux
uv run nika env run isp_abilene_ebgp_rpki
uv run nika env run isp_abilene_ebgp_rtbh
uv run nika traffic run matrix-replay --mode demands --max-intervals 1 --unit K --background
```

See the [SNDlib ISP scenarios reference](../operations/network-scenarios.md#sndlib-isp-scenarios) for the shared compiler, backend bindings, and control knobs.

## Add an injectable failure

Failures live under `src/nika/problems/<failure_domain>/`. The directory name must match the class `failure_domain`. Cross-domain base classes and helpers live under `src/nika/problems/support/`; support packages must not define registered failures. The registry discovers a concrete `ProblemBase` subclass when it sets `root_cause_name`, validates all taxonomy fields, and builds `META` during import. Put attacks, spoofing, and poisoning failures under `security`.

Each fault is a single `ProblemBase` subclass that implements injection, verification, recovery, and unified ground truth via `get_ground_truth()`. Do not split one fault into separate Detection / Localization / RCA classes.

```python
from pydantic import BaseModel, Field

from nika.problems.base import (
    FailureDomain,
    ProblemBase,
    build_verify_result,
)
from nika.problems.rca.inventory import interface_on
from nika.problems.support.oracle import OraclePlaybook, contains, shell


class MyFaultParams(BaseModel):
    host_name: str = Field(description="Target host.")
    intf_name: str = Field(default="eth0", description="Target interface.")


class MyFault(ProblemBase):
    failure_domain = FailureDomain.LINK_INTERFACE
    symptom_probe = "path_ping"
    symptom_class = "unreachable"
    root_cause_name = "my_fault"
    description = "Link attachment is down on the target interface."
    TAGS = ["link"]
    Params = MyFaultParams

    symptom_desc = "Users report intermittent connectivity."

    def __init__(self, scenario_name: str | None, **kwargs):
        super().__init__(scenario_name, **kwargs)

    def inject_fault(self, params: MyFaultParams):
        self._original_state = self.runtime.get_interface_operstate(params.host_name, params.intf_name)
        if self._original_state != "up":
            raise RuntimeError("The target interface must be up before injection.")
        self.runtime.set_interface_state(params.host_name, params.intf_name, "down")

    def root_cause_resources(self, params: MyFaultParams):
        return [interface_on(self.net_env, params.host_name, params.intf_name)]

    def verify_fault(self, params: MyFaultParams) -> dict:
        operstate = self.runtime.get_interface_operstate(params.host_name, params.intf_name)
        return build_verify_result(
            fault_type=self.root_cause_name,
            verified=operstate == "down",
            details={"host": params.host_name, "intf": params.intf_name, "operstate": operstate},
        )

    def oracle_playbook(self, params: MyFaultParams) -> OraclePlaybook:
        host, intf = params.host_name, params.intf_name
        return OraclePlaybook(
            finding=f"{host}:{intf} is operationally down.",
            steps=[
                shell(
                    host,
                    f"ip -d link show dev {intf}",
                    f"Check the operational state of {host}:{intf}.",
                    contains(r"state DOWN|NO-CARRIER", f"{host}:{intf} is operationally down"),
                    evidence=True,
                ),
            ],
        )

    def recover_fault(self, params: MyFaultParams) -> dict:
        original = getattr(self, "_original_state", None)
        if original not in {"up", "down"}:
            return build_verify_result(self.root_cause_name, False, {"error": "Original interface state is unavailable."})
        self.runtime.set_interface_state(params.host_name, params.intf_name, original)
        observed = self.runtime.get_interface_operstate(params.host_name, params.intf_name)
        return build_verify_result(self.root_cause_name, observed == original, {"operstate": observed})
```

Notes:

- Set `failure_domain`, `symptom_probe`, `symptom_class`, `root_cause_name`, and `Params` on the class. `META` is auto-generated; you do not define it by hand.
- Place the implementation under the matching subsystem directory.
- `description` is a short explanation of what the failure ID means for the agent submission ontology (and preferred registry text). Name the root cause only. Do not include injection method, artifact names, verification evidence, or differential shortcuts such as "X fails while Y still works".
- `symptom_desc` is optional user-facing symptom text. When `description` is omitted, the registry description falls back to `symptom_desc`, then `root_cause_name`.
- `inject_fault()` should mutate only the selected lab instance.
- Agents can compare devices, so leave no change that singles out the target beyond the root cause itself. Supporting configuration that the fault needs but that is not its root cause, such as a policy that admits a prefix flood, goes on every comparable device, as `bgp_max_prefix_exceeded` does.
- NIKA already removes two on-disk shortcuts. When an environment starts, it deletes the `/hostlab` directory inside every Kathara node, which holds that node's original lab files, and saves every FRR router's running config. After injection, it recreates every FRR router's saved config files, keeping each router's own content, and gives them all one shared timestamp.
- `verify_fault()` must prove the injection artifacts are present (nft/tc/config/process/quota). Failed verification marks the injection as failed and stops the run. Do not put slow network-impact probes in `verify_fault`; put those in the test-path API `nika.validation.symptom.evaluate_symptom` (contracts under `src/nika/validation/symptom/`).
- Capture recovery state in controller memory before mutation, and call `recover_fault(params)` on the injecting instance in the same Python process. Undo only the failure's changes. Return `verified=True` only after reading back the restored state; report missing snapshots or failed restoration explicitly. Test repeated recovery, partial injection, and healthy behavior after protocol convergence.
- `MultiFaultProblem.recover_fault()` undoes attempted injections in reverse order. It stops at a failed recovery and retains that step and the earlier steps for retry, preserving the order of dependent snapshots.
- Implement `root_cause_resources(params)` so NIKA can derive structured RCA ground truth from injection parameters. Do not maintain a second root-cause table. Use `link_containing_endpoint` for controller-side cable faults (`link_down`, `link_flap`, `link_packet_corruption`); use `interface_on` when the mutated object is an interface. See [Root-cause ground truth and scoring](../benchmarks/root-cause-evaluation.md).
- Implement `oracle_playbook(params)` with the reference diagnosis an operator would follow to confirm this fault through the agent's MCP tools. A contract test rejects a failure without one. See [Write a playbook for a new failure](../benchmarks/oracle-solver.md#write-a-playbook-for-a-new-failure).
- `Params` must be a Pydantic model. `nika failure describe` and benchmark YAML validation use it as the injection schema.
- Declare compatibility on the class: `TAGS` (subset of the scenario tags), optional `COMPATIBLE_COLUMNS` (shared sets live in `problems/support/compatible_columns.py`), `supported_backends`, and `isp_protocol` when the failure needs a specific ISP protocol stack. `ProblemBase.is_compatible()` is the single predicate used by the registry and benchmark generation.
- Set `native_router_operations` when the failure can target routers that have a fault-operations provider: IOS XR, RouterOS and SONiC. List the operations of `RouterFaultOps` (`problems/support/router_ops.py`) that its native path calls through `native_fault_ops()` or `router_fault_ops()`; use an empty set when the failure acts outside the router OS, such as on the container interface. A failure whose FRR implementation needs nothing else from the node can list `frr_shell`, which platforms that route with FRR (SONiC) implement. The default `None` keeps the failure on FRR and Linux nodes. Generation drops targets on native routers whose vendor provider does not implement every listed operation, so do not keep a vendor × failure table.
- SR Linux routers have no provider: a failure supports them through its `containerlab` branch, which it declares by listing `containerlab` in `supported_backends`. Without `supported_backends`, the failure runs on Kathara, and on Containerlab only with SONiC routers.
- Leave `TRAFFIC_PROFILE` unset unless the symptom cannot show under the environment's baseline traffic (`BASELINE_TRAFFIC`, see [Baseline traffic in generated tasks](../operations/network-scenarios.md#baseline-traffic-in-generated-tasks)). A failure-specific profile makes the traffic itself a hint about the failure class.
- Set `minimum_path_rate_kbps` when the symptom shows only where the path forwards faster than the fault slows a flow, such as a CPU-starved receiver. Generation skips device profiles whose routers cap the path below it (`NetworkEnvBase.path_rate_limit_kbps`).
- List instance attributes that should be recorded in session injection metadata in `RECORDED_ATTRS`.
- Declare benchmark targets on the class; `nika benchmark generate` has no per-failure code. Override `benchmark_inject_params(ctx)` to return the canonical inject params for `ctx.scenario` (the default targets `ctx.host0`), drawing only from `ctx.rng` so cases stay reproducible. Set `BENCHMARK_TARGETS` (`"node"`, `"link"`, or `"canonical"`) to choose how variants are enumerated, plus `BENCHMARK_TARGET_ROLE`, `BENCHMARK_POINT_TO_POINT`, or `BENCHMARK_TUNNEL_IFACE` when they apply. Override `benchmark_inject_options`, `validate_benchmark_inject`, or `coordinate_benchmark_inject` (with `BENCHMARK_COORDINATES`) only for failure-specific enumeration, validation, or multi-fault pairing. Shared target helpers live in `problems/support/benchmark_targets.py`.

Verify the problem:

```shell
uv run nika failure list
uv run nika failure describe my_fault
uv run nika env run my_scenario -s s
uv run nika failure inject my_fault --set host_name=pc1 --set intf_name=eth0
uv run nika failure ps
uv run nika agent run --agent oracle
```

The last command runs your `oracle_playbook` against the injected failure and writes `oracle.json` to the session directory.

## Generate traffic

Every environment declares always-on [business traffic](../operations/network-scenarios.md#business-traffic). Tasks add a matrix-driven load with a [background traffic profile](../operations/network-scenarios.md#background-traffic-profiles). The profile planner reads only generic environment data: host nodes, `probe_intent()` isolation, and, for the `demand` pattern, `traffic_demands()`. Override `traffic_demands()` to return `{(src_host, dst_host): weight}` when your environment has a measured demand matrix. When endpoint nodes have no Python, list them in `traffic_pod_nodes()` and start their programs in `start_traffic_programs()`; the Kubernetes environments do this with host-network pods ([`k8s_traffic_pods.py`](../../src/nika/net_env/utils/k8s_traffic_pods.py)).

Symptom probes find their endpoints through environment hooks, so they work on every router platform. Override `link_symptom_targets(node, intf)` to name the observer and destination for a link that the default probe path does not cross, and `nat_probe_server()` to name the outside Linux server that NAT probes listen on.

For one-off load during development, use the built-in generators below.

OD-matrix iperf3 traffic:

```shell
nika traffic run od --all-to-host pc2 --mbps 20 --interval 60
nika traffic run od --mesh-mbps 5 --interval 300 --background
```

Web browsing traffic requires the scenario to define `web_urls` and web servers discoverable by `load_machines()`:

```shell
nika traffic run web --pages-min 2 --pages-max 5 --no-loop
```

For faults that create traffic as the root cause, keep that logic inside the problem class. For background or validation traffic, prefer the traffic CLI or generator APIs.

## Add benchmark tasks

Benchmark YAML rows use the same names and injection parameters as the CLI:

```yaml
cases:
  - scenario: my_scenario
    topo_size: s
    problem: my_fault
    inject:
      host_name: pc1
      intf_name: eth0
  - scenario: my_scenario
    topo_size: s
    problem: healthy
    inject: {}
    root_causes: []
```

A multi-fault row uses `problems: [first_failure, second_failure]` and nests injection parameters under each failure ID in `inject`. Benchmark execution converts these failures into persistent events at `0s` and starts diagnosis after the initial injections are verified. To give the agent or telemetry an observation interval between failures, declare distinct offsets in [`schedule.events`](../benchmarks/scheduling.md#define-the-tasks-events). Standalone multi-failure injection honors a failure class's `MULTI_INJECT_DWELL_SEC` (zero by default); benchmark scheduling does not use that delay.

Regenerate the candidate catalog and refresh the failure × scenario tables in [Benchmark configuration](../benchmarks/benchmark-configuration.md) after adding a failure or scenario:

```shell
uv run nika benchmark generate
uv run python scripts/render_coverage_matrix.py --write-docs
```

Review the YAML and docs table diffs.

Run a single task:

```shell
uv run nika benchmark run my_scenario --problem my_fault -s s \
  --set host_name=pc1 --set intf_name=eth0 \
  -a mock
```

Run a YAML file:

```shell
uv run nika benchmark run --config benchmark/my_cases.yaml \
  --result_dir results/my_cases \
  -a mock
```

## Validate the change

- `uv run nika env list` shows the scenario.
- `uv run nika env run <scenario>` deploys and creates a session.
- `uv run nika failure describe <problem>` shows the expected schema.
- `uv run nika failure inject <problem> --set ...` verifies successfully.
- `uv run nika benchmark run ... -a mock` completes without external LLM credentials.
- The session directory contains `ground_truth.json`, `run.json`, `events.jsonl`, and evaluation artifacts.
- If compatibility or target enumeration changes, regenerate the candidate pool (`nika benchmark generate`) and the coverage tables in [Benchmark configuration](../benchmarks/benchmark-configuration.md).

### Validate device-profile cells

Declared compatibility says a failure should work on an IOS XR, RouterOS or SONiC deployment; an execution run shows that it does. `nika benchmark validate-profiles` covers every router platform whose failures run through a fault-operations provider: the Kathara native profiles and the Containerlab SONiC profile. It takes one representative case per (environment, `device_profile`, failure) cell of the working pool, preferring a case that targets a router of that platform. It deploys the case, injects it, checks `verify_fault` and the ground truth, runs `recover_fault` when the failure defines it, and closes the lab.

Before running validation, prepare the vendor images locally using the [IOS XR setup](../operations/network-scenarios.md#ios-xr-simple-bgp-scenario) or [RouterOS setup](../operations/network-scenarios.md#routeros-simple-bgp-scenario). RouterOS also needs `/dev/kvm`, with nested virtualization enabled when the host is a VM. SONiC cells use the [SONiC virtual switch image](../operations/network-scenarios.md#sonic-routers-on-containerlab), which `uv run nika images prepare` downloads. The validator skips cells whose image is missing without recording a result.

```shell
uv run nika benchmark validate-profiles --list                 # cells and last result
uv run nika benchmark validate-profiles --native-only          # cells that target native routers
uv run nika benchmark validate-profiles --environment dc_clos --device-profile routeros
uv run nika benchmark validate-profiles --environment min3clos --device-profile sonic
```

Each result is written to `benchmark/working/validation/device_profiles.yaml` as `validated`, `failed` (with the stage and error) or `unsupported` (a `RuntimeCapabilityError`), with the NIKA commit, vendor image tag and date. Do not edit this file by hand. Cells run one at a time under `/tmp/nika-heavy-lab.lock`. Recorded cells are skipped so an interrupted run resumes; validated records without `recovery: restored` are rerun. Pass `--rerun` to repeat recorded cells. Run it on demand or nightly, not for every change: a native lab takes several minutes to boot. The base ISP scenarios share one capability surface, so they form a single `isp` environment.

The coverage matrix shows the declared compatibility and the last result per cell. `nika benchmark generate --validated-only` keeps IOS XR, RouterOS and SONiC cases only for validated cells.

Update the [failure reference](../operations/failures.md) or [network scenario reference](../operations/network-scenarios.md) in the same change when the registry or runtime behavior changes.
