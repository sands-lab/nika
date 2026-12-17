# Create benchmark tasks

Start with an existing network and failure. Use [a task file](../benchmarks/scheduling.md#organize-task-files) or [Python](../benchmarks/benchmark-configuration.md#run-a-task-from-python) to combine them. To extend the catalog, [add a scenario](#add-a-network-scenario), [define a failure](#add-an-injectable-failure) or [generate traffic](#generate-traffic).

Check the [scenario validation rules](../../specs/scenario-validation.md) when defining a healthy environment. The [benchmark construction contract](../../specs/benchmark-construction.md) explains how a candidate qualifies for a release.

## Understand the task model

A task specifies the incident to reproduce and the diagnosis objective. Choose a network scenario, the failures and their injection parameters (or a healthy control), and the traffic workload. A trial runs an agent on that task and produces a separate result.

Use `failure` for one failure or `failures` for a list. In a static task, each `inject` parameter map accepts strings and numbers only. Unquoted YAML booleans fail validation, so write boolean-valued failure parameters as quoted strings such as `"true"` or `"false"` where the failure's parameter schema accepts them. Choose `failure: healthy` to run the baseline. For a [scheduled incident](../benchmarks/scheduling.md), declare each failure and its `inject` map inside `schedule.events` and omit those top-level fields. Scheduled-event `inject` maps validate directly against the failure's parameter schema and do not require quoting boolean values.

To try a healthy task, save the following as `healthy.yaml` and run `uv run nika benchmark run --config healthy.yaml` with your configured agent. To try a failure, use the [task file examples](../benchmarks/scheduling.md#organize-task-files).

```yaml
scenario: dc_clos
topo_size: s
failure: healthy
```

---

The rest of this guide covers extending the catalog. Start with the part you need. A new task that uses existing capabilities needs only its task definition.

## Add a network scenario

Network environments implement `NetworkEnvBase` and bind to Kathará or Containerlab through the runtime layer. Read the [network scenario reference](../operations/network-scenarios.md) before adding another scenario ID; an existing parameterized scenario may already cover the topology.

1. Add a single-backend lab under `src/nika/net_env/<scenario>/`. Only multi-backend scenarios use backend subdirectories, such as `src/nika/net_env/isp/kathara/` and `src/nika/net_env/isp/containerlab/`. Shared backend helpers belong in `src/nika/net_env/utils/kathara/` or `src/nika/net_env/utils/containerlab/`.
2. Implement a class that sets `LAB_NAME`, initializes the backend lab/topology, and sets `self.name` and `self.desc`. Declare each machine's role with `declare_machine()` before `load_machines()` builds the host and router lists.
3. If the scenario has sizes, accept `topo_size` in `__init__` and declare the supported sizes in `NetEnvSpec.topo_size`.
4. Declare the scenario in `src/nika/net_env/<scenario>/scenario.py`. The registry discovers this file on the next invocation. Keep option rules, probes and fault targets that only this scenario needs in the same directory, and override the matching `NetEnvSpec` or `NetworkEnvBase` method where the framework needs them.
5. Reference images by a pinned name: `nika_image("<name>")` for local `nika/*` builds (tagged with the benchmark version), and a `repo:tag@sha256:<digest>` reference for upstream images. Never use a floating tag such as `latest` on its own.

The following two files connect two office computers on one Ethernet segment. This environment has a fixed topology, so omit `topo_size` and run it without `-s`. Keep `benchmark_excluded=True` while developing it. To deploy it, [install Kathará and the NIKA images](../operations/installation.md) including `nika/base`.

Save this as `src/nika/net_env/office_pair/scenario.py`. Keep imports light so listing scenarios works without the backend installed.

```python
from nika.net_env import NetEnvSpec

ID = "office_pair"

SCENARIOS = (
    NetEnvSpec(
        lab_name=ID,
        module=f"{__package__}.lab",
        class_name="OfficePair",
        tags=("link", "icmp", "pc"),
        supported_backends=("kathara",),
        benchmark_excluded=True,
    ),
)
```

Save the deployment and readiness check as `src/nika/net_env/office_pair/lab.py`. The default probe runs from `pc1` to `pc2`. A probe from either host targets its peer. Startup and full verification share the same check because it sends just one ping with a timeout.

```python
from Kathara.model.Lab import Lab

from nika.net_env import (
    NetworkEnvBase,
    NodeRole,
    ProbePath,
    build_lab_verify_result,
    nika_image,
)
from nika.probes import ping_stats

from .scenario import ID


class OfficePair(NetworkEnvBase):
    LAB_NAME = ID
    ADDRESSES = {"pc1": "192.0.2.1", "pc2": "192.0.2.2"}
    PROBE_PEERS = {"pc1": "pc2", "pc2": "pc1"}

    def __init__(self):
        super().__init__()
        self.name = self.LAB_NAME
        self.desc = "Two office computers on the same Ethernet segment."
        self.lab = Lab(self.name)
        for host, address in self.ADDRESSES.items():
            self.lab.new_machine(host, image=nika_image("base"))
            self.lab.connect_machine_to_link(host, "A")
            self.lab.create_file_from_list(
                [f"ip addr add {address}/24 dev eth0"], f"{host}.startup"
            )
            self.declare_machine(host, role=NodeRole.HOST, capabilities=("linux",))
        self.load_machines()

    @classmethod
    def default_probe_path(cls, **deployment):
        return ProbePath(src_host="pc1", dst_ip=cls.ADDRESSES["pc2"], peer_host="pc2")

    @classmethod
    def host_probe_path(cls, host, path, *, peer_host):
        peer = cls.PROBE_PEERS[host]
        return ProbePath(src_host=host, dst_ip=cls.ADDRESSES[peer], peer_host=peer)

    def startup_verify_lab(self):
        return self.verify_lab()

    def verify_lab(self):
        ping = ping_stats(self.get_runtime(), "pc1", self.ADDRESSES["pc2"], count=1)
        reachable = ping.received == 1
        return build_lab_verify_result(
            scenario_name=self.LAB_NAME,
            verified=reachable,
            checks={"pc2_reachable": reachable},
            details={"ping": ping.raw},
        )
```

Run the commands below from the checkout. Replace `SESSION_ID` with the ID printed at startup. The first ping should receive a reply. After the built-in `link_down` fault, the second ping should fail. Close the session even if a check fails.

```shell
uv run nika env list
uv run nika env run office_pair
uv run nika exec --session_id SESSION_ID pc1 "ping -c 1 -W 1 192.0.2.2"
uv run nika failure inject link_down --session_id SESSION_ID --set host_name=pc1 --set intf_name=eth0
uv run nika exec --session_id SESSION_ID pc1 "ping -c 1 -W 1 192.0.2.2"
uv run nika session close --session_id SESSION_ID -y
```

### Extend a scenario

For a second backend and multiple router platforms, see the [DC Clos declaration](../../src/nika/net_env/dc_clos/scenario.py). Router platform declarations (backend pairing, images, MCP servers, and fault-operations providers) live in [`nika.platforms`](../../src/nika/platforms/__init__.py). If a symptom check needs a specific pair of hosts, define `default_probe_path` or `host_probe_path` on the scenario class. See the [probe path tests](../../tests/nika/validation/test_path_probes.py).

For a scenario with more than one backend, set `backend_bindings` to one `BackendEnvBinding` per backend. Keep the scenario ID and backend-neutral semantics the same across bindings.

`NetEnvSpec` is the only place for scenario metadata; do not repeat `TAGS` or `TOPO_SIZE` on the class or add the scenario name to framework lists. Optional spec fields:

- `family`: release split-coverage family (defaults to the scenario ID).
- `heavy_lab`: host-shared heavy lab that the benchmark runner schedules exclusively.
- `benchmark_excluded`: keep the scenario out of the generated candidate pool.
- `coverage_major`: list the scenario as major in pool audits and coverage reports.
- `licensed_images`: images need a licensed vendor download (`install.sh --with-vendor-images`).
- `capabilities`: `frozenset` of `ScenarioCapability` tags from [`nika.net_env.capabilities`](../../src/nika/net_env/capabilities.py) declared for failure compatibility and setup (for example, `CAP_K8S_IMAGE_CACHE` enables host-caching and sideloading k3s workload images and backs the read-only `k8s_image_cache` property).
- `variant_capabilities`: mapping from `coverage_variants` keys to additional capability tags; `effective_capabilities(config)` unions scenario and variant tags.
- `image_dockerfiles`: mapping from scenario-local image references to Dockerfile paths relative to the `nika` package root (resolved with `pkg_path(...)`, for example `"net_env/isp/rpki/Dockerfile.routinator"`).

Scenario-specific target knowledge and capability adapters stay on the lab class:

- `target_roles()` returns role → node lists (`hosts`, `routers`, `web`, `attacker_pool`, `access_routers`, `bgp_originators`, and the optional `edges` / `l2_endpoints`). Override it when the generic inventory is too broad, for example to exclude guest hosts or spine routers.
- `default_probe_path()` returns the scenario's default `ProbePath` (probe source host, destination, URLs) used by injection helpers and symptom tests. Set `dst_host` when the destination is an end host, so a fault on that host is probed from another one.
- Capability adapter methods (such as `isp_bgp_capability()` or `web_tier_capability()`) implement the typed protocols in [`nika.net_env.capabilities`](../../src/nika/net_env/capabilities.py) so failures query scenario-specific behavior without importing concrete scenario packages.

To include a monitored host in [Prometheus telemetry](../operations/network-scenarios.md#which-devices-export-prometheus-metrics), add `"node_metrics"` to that host's capabilities. For example, set `capabilities=("linux", "node_metrics")` on pc1. The image must provide `prometheus-node-exporter`, `socat` and an iproute2 `ip` with VRF support. The `nika/base` image includes all three. On Containerlab, see the [management network requirements](../operations/network-scenarios.md#management-network). Install `gnmic` on the machine running NIKA with [the installer](../operations/installation.md).

```shell
uv run nika env run office_pair --telemetry prometheus
uv run nika exec --session_id SESSION_ID telemetry_collector "curl -s http://127.0.0.1:9090/api/v1/query --data-urlencode 'query=up{job=\"node\"}'"
uv run nika session close --session_id SESSION_ID -y
```

Each entry in `data.result` is one scrape target: `metric.node` names the device and `value[1]` is `"1"` when the last scrape succeeded and `"0"` when it failed. A host without `node_metrics` has no entry. In this example, with `node_metrics` on `pc1` only, `pc1` appears with `"1"` and `pc2` does not appear. If `pc1` is missing, open `nika.jsonl` in the session's results directory (by default `results/<session_id>/nika.jsonl`) and find the `telemetry_configured` event whose `data.kind` is `prometheus`. If its `data.unconfigured` list names `pc1`, NIKA could not configure an exporter there; check the image requirements and, on Containerlab, the management path above.

Each SNDlib graph is its own scenario ID (`isp_abilene`, `isp_france`, …). Base ISP scenarios omit `-s` and still accept protocol flags. Kathará (FRR) and Containerlab (Nokia SR Linux) share the same IDs. RPKI and RTBH are named specials only:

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

Start with a concrete root cause and the resource it changes. Place one `Failure` subclass in `src/nika/failures/<failure_domain>/`. Keep shared helpers in `src/nika/failures/support/`. See the [fault lifecycle contract](../../specs/fault-lifecycle.md) for registration, platform support, verification and recovery.

The example checks the state of a single interface and measures how its loss affects connectivity. The [symptom probe](../../specs/fault-lifecycle.md#injection-evidence-and-diagnosis) compares the healthy path with the path after injection. Import the two functions inside `custom_probes()` so listing failures does not load the probe implementations.

When a failure targets a native router, check two things separately. Declare the operations needed to inject and verify the fault in `native_router_operations`. Then confirm that the [reference diagnosis](../benchmarks/oracle-solver.md#write-a-playbook-for-a-new-failure) can observe the symptom through a tool available to the agent on that node. For example, `link_down` acts on the attachment outside the router OS, but its playbook still needs to read carrier through the device's own CLI.

The interface example below is partial. Complete these steps before using a new failure in a benchmark. See [LinkFailure](../../src/nika/failures/link_interface/link.py) for a complete example that targets a cable.

- Set `BENCHMARK_TARGETS` to `node`, `link` or `canonical`. Use `ctx.rng` for any random choice in `benchmark_inject_params(ctx)`. Check that `benchmark_inject_options(ctx, base)` enumerates only [valid targets](../../specs/fault-lifecycle.md#compatibility-and-targets) and that each maps to the resource the fault changes.
- Implement `oracle_playbook()` and verify that the oracle can diagnose the fault using tools available to the agent.
- Save the original state during injection. In `recover_fault()`, restore it and read it back before reporting success. Check that the healthy behavior returns.
- Document the mechanism and its [public evidence](../../specs/fault-lifecycle.md#public-evidence) in [failure-sources.json](../../specs/failure-sources.json). Add a row to [failure-reference.md](../../specs/failure-reference.md), then run `uv run python scripts/failure_sources.py --require-complete --write-docs` to refresh the links.

If the fault always affects just the node named by `host_name`, inherit `HostFailure` from `nika.failures` and omit `root_cause_resources`. The example below targets an interface.

```python
from pydantic import BaseModel, Field

from nika.failures import (
    CustomProbes,
    FailureDomain,
    Failure,
    build_verify_result,
    interface_on,
)

class MyFaultParams(BaseModel):
    host_name: str = Field(description="Target host.")
    intf_name: str = Field(default="eth0", description="Target interface.")

class MyFault(Failure):
    failure_domain = FailureDomain.LINK_INTERFACE
    root_cause_name = "my_fault"
    description = "Link attachment is down on the target interface."
    TAGS = ["link"]
    Params = MyFaultParams

    symptom_desc = "Users report that a workstation is unreachable."
    symptom_probe = "custom"
    symptom_class = "unreachable"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.link_interface import path_probes as probes

        return CustomProbes(
            baseline=probes.link_path_baseline, symptom=probes.link_path_lost
        )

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
            self,
            verified=operstate == "down",
            details={"host": params.host_name, "intf": params.intf_name, "operstate": operstate},
        )

    def recover_fault(self, params: MyFaultParams) -> dict:
        original = getattr(self, "_original_state", None)
        if original not in {"up", "down"}:
            return build_verify_result(self, False, {"error": "Original interface state is unavailable."})
        self.runtime.set_interface_state(params.host_name, params.intf_name, original)
        observed = self.runtime.get_interface_operstate(params.host_name, params.intf_name)
        return build_verify_result(self, observed == original, {"operstate": observed})
```

`MyFault` keeps the original state on the failure object, so call `recover_fault` on the object that injected the failure.

Verify the failure in a running session. Substitute your scenario, device and interface, and use the session ID printed by `nika env run`.

```shell
uv run nika failure list
uv run nika failure describe my_fault
uv run nika env run office_pair
uv run nika failure inject my_fault --session_id SESSION_ID --set host_name=pc1 --set intf_name=eth0
uv run nika failure ps --session_id SESSION_ID
uv run nika exec --session_id SESSION_ID pc1 "ping -c 1 -W 1 192.0.2.2"
uv run nika session close --session_id SESSION_ID -y
```

Check for the verified injection and the failed ping separately. Once you have implemented a reference diagnosis, run `uv run nika agent run --agent oracle --session_id SESSION_ID` before closing the session. The oracle writes `oracle.json` to the session directory.

## Generate traffic

Built-in scenarios declare [business traffic](../operations/network-scenarios.md#business-traffic). For a quiet lab, keep the default `business_workload()`. To declare business traffic for an environment, return a `BusinessWorkload` from `business_workload()` ([`nika.traffic.workload`](../../src/nika/traffic/workload.py)):

```python
from nika.traffic.workload import (
    BULK_DOWNLOAD,
    BusinessWorkload,
    WorkloadExercise,
    WorkloadProcess,
)

class MyEnv(NetworkEnvBase):
    def business_workload(self) -> BusinessWorkload | None:
        return BusinessWorkload(
            processes=(
                WorkloadProcess("srv", "file_server", "filedist", ("--rate", "5000k")),
                WorkloadProcess("pc1", "file_sync", "filesync", ("http://10.0.0.2:8080/large.bin",)),
            ),
            exercises=(WorkloadExercise(BULK_DOWNLOAD, ("pc1",)),),
        )
```

- `WorkloadProcess(node, app, command, args)` runs the standalone program `app` from [`nika/traffic/apps/`](../../src/nika/traffic/apps/) on `node`, installed as `/usr/local/bin/<command>`. Choose neutral command names that describe the service, since agents see them in `ps`. Each `(node, command)` pair is unique. Starting is idempotent. If any process does not stay up, the session start fails.
- `exercises` records what the traffic guarantees as a `(kind, target)` pair (`realtime_bulk_contention`, `bulk_download`, `bulk_transit`, `nat_sessions`, `vip_keepalive_sessions`, or `fan_in_bursts`). A failure whose symptom needs traffic sets `SYMPTOM_WORKLOAD` to a kind and implements `symptom_workload_target(inject)` so target generation and inject validation keep only exercised targets. Keep the traffic light enough for size `l` and below link saturation so ping probes do not read baseline traffic as a fault.

Available workload apps in [`nika/traffic/apps/`](../../src/nika/traffic/apps/):

| App | Behavior |
| --- | --- |
| `file_server` | Static HTTP server with a per-connection pacing limit (`--rate`); a request can ask for a lower rate with `?rate=` |
| `file_sync` | Downloads URLs in a loop with a random pause; `--parallel` syncs each URL on its own connection |
| `media_peer` | Sends and receives constant-rate RTP over UDP, marked DSCP EF (`--peer HOST:PORT/KBPS[/BYTES]`); logs per-stream receive loss and RFC 3550 jitter to `--log` |
| `web_service` | HTTP/1.1 service with long-poll, object, and upload routes |
| `web_client` | Persistent long-poll or telemetry sessions, parallel page loads, and uploads |
| `browser` | Users fetching random URLs over HTTP or HTTPS with a random pause, resolving names each time; optional gzip decoding and keep-alive connections |
| `fanout` | Partition/aggregate over UDP: an `aggregator` queries every `worker` at once and each answers with a block of datagrams |
| `api_client` | Calls HTTP APIs on a schedule from `--workers` threads, opening a new connection per request; `--body` sends JSON `POST` requests |
| `object_sync` | Object store (`store`) and backup agent (`backup`) that uploads objects over HTTP to weighted `--store` servers |
| `change_window` | Applies a benign FRR configuration edit through `vtysh` from time to time, like an operator change window |

Tasks add a matrix-driven load with a [background traffic profile](../operations/network-scenarios.md#background-traffic-profiles). The profile planner reads only generic environment data: host nodes, `probe_intent()` isolation, and, for the `demand` pattern, `traffic_demands()`. Override `traffic_demands()` to return `{(src_host, dst_host): weight}` when your environment has a measured demand matrix. When endpoint nodes have no Python, list them in `traffic_pod_nodes()` and start their programs in `start_traffic_programs()`; the Kubernetes environments do this with host-network pods ([`k8s_traffic_pods.py`](../../src/nika/net_env/utils/k8s_traffic_pods.py)).

Symptom probes find their endpoints through environment hooks, so they work on every router platform. Override `link_symptom_targets(node, intf)` to name the observer and destination for a link that the default probe path does not cross, and `nat_probe_server()` to name the outside Linux server that NAT probes listen on.

For one-off load during development, use the built-in generators below.

OD-matrix iperf3 traffic:

```shell
uv run nika traffic run od --all-to-host pc2 --mbps 20 --interval 60
uv run nika traffic run od --mesh-mbps 5 --interval 300 --background
```

Web browsing traffic requires the scenario to define `web_urls` and web servers discoverable by `load_machines()`:

```shell
uv run nika traffic run web --pages-min 2 --pages-max 5 --no-loop
```

For faults that create traffic as the root cause, keep that logic inside the failure class. For background or validation traffic, prefer the traffic CLI or generator APIs.

## Add benchmark tasks

To run a fault and a healthy control on the two-host example, save this file as `benchmark/my_cases.yaml`.

```yaml
cases:
  - scenario: office_pair
    failure: my_fault
    inject:
      host_name: pc1
      intf_name: eth0
  - scenario: office_pair
    failure: healthy
    inject: {}
    root_causes: []
```

For `failures: [first_failure, second_failure]`, put one parameter map under each failure name in `inject`. Diagnosis starts once both failures are active and verified. To give the agent or telemetry an observation interval between failures, declare distinct offsets in [`schedule.events`](../benchmarks/scheduling.md#define-the-tasks-events). Standalone multi-failure injection honors a failure class's `MULTI_INJECT_DWELL_SEC` (zero by default); benchmark scheduling does not use that delay.

Regenerate the candidate catalog and [coverage matrix](../../specs/generated/coverage-matrix.md) after adding a failure or scenario.

```shell
uv run nika benchmark generate
uv run python scripts/render_coverage_matrix.py --write-docs
```

Review the YAML and docs table diffs. If a target is missing, look in the printed rejection counts: `no_reference_diagnosis` means the failure's [`oracle_playbook()`](../benchmarks/oracle-solver.md) has no step that shows the fault on that node.

Run a single task:

```shell
uv run nika benchmark run office_pair --problem my_fault \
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
- `uv run nika failure describe <failure>` shows the expected schema.
- `uv run nika failure inject <failure> --set ...` verifies successfully.
- `uv run nika benchmark run ... -a mock` completes without external LLM credentials.
- The session directory contains `ground_truth.json`, `run.json`, `nika.jsonl`, and evaluation artifacts.
- If compatibility or target enumeration changes, [regenerate the candidate catalog and coverage matrix](#add-benchmark-tasks).

### Validate device-profile cells

Declared compatibility says a failure should work on an IOS XR, RouterOS or SONiC deployment; an execution run shows that it does. `nika benchmark validate-profiles` covers every router platform whose failures run through a fault-operations provider: the Kathará native profiles and the Containerlab SONiC profile. It takes one representative case per (environment, `device_profile`, failure) cell of the working pool, preferring a case that targets a router of that platform. It deploys the case, injects it, checks `verify_fault` and the ground truth, runs `recover_fault` when the failure defines it, and closes the lab.

Before running validation, prepare the vendor images locally using the [IOS XR setup](../operations/network-scenarios.md#ios-xr-simple-bgp-scenario) or [RouterOS setup](../operations/network-scenarios.md#routeros-simple-bgp-scenario). RouterOS also needs `/dev/kvm`, with nested virtualization enabled when the host is a VM. SONiC cells use the [SONiC virtual switch image](../operations/network-scenarios.md#sonic-routers-on-containerlab), which `uv run nika images prepare` downloads. The validator skips cells whose image is missing without recording a result.

```shell
uv run nika benchmark validate-profiles --list                 # cells and last result
uv run nika benchmark validate-profiles --native-only          # cells that target native routers
uv run nika benchmark validate-profiles --environment dc_clos --device-profile routeros
uv run nika benchmark validate-profiles --environment min3clos --device-profile sonic
```

Each result is written to `benchmark/working/validation/device_profiles.yaml` as `validated`, `failed` (with the stage and error) or `unsupported` (a `RuntimeCapabilityError`), with the NIKA commit, vendor image tag and date. Do not edit this file by hand. Cells run one at a time under `/tmp/nika-heavy-lab.lock`. Recorded cells are skipped so an interrupted run resumes; validated records without `recovery: restored` are rerun. Pass `--rerun` to repeat recorded cells. Run it on demand or nightly, not for every change: a native lab takes several minutes to boot. The base ISP scenarios share one capability surface, so they form a single `isp` environment.

The coverage matrix shows the declared compatibility and the last result per cell. `nika benchmark generate --validated-only` keeps IOS XR, RouterOS and SONiC cases only for validated cells.

Update the [failure reference](../../specs/failure-reference.md) or [network scenario reference](../operations/network-scenarios.md) in the same change when the registry or runtime behavior changes.
