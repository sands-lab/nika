# Create benchmark tasks

A task combines a network environment, its failures (or none, for a healthy control) and a traffic workload, so you can reproduce one incident for an agent. If NIKA already has the environment and failure you need, [write a task file](#write-a-task-file) and stop there. Otherwise, extend the catalog first: [add a network scenario](#add-a-network-scenario), [add an injectable failure](#add-an-injectable-failure) or [generate traffic](#generate-traffic), then [add benchmark tasks](#add-benchmark-tasks) that use them.

This guide gives the shortest working path for each part. The full rules live in the contracts: [scenario validation](../../specs/scenario-validation.md) for environments, the [fault lifecycle](../../specs/fault-lifecycle.md) and [failure reference](../../specs/failure-reference.md) for failures, and [benchmark construction](../../specs/benchmark-construction.md) for how a task qualifies for a benchmark release.

## Write a task file

A task file names the scenario, the failure and its injection parameters. Save the following as `healthy.yaml` and run `uv run nika benchmark run --config healthy.yaml` with your configured agent:

```yaml
scenario: dc_clos
topo_size: s
failure: healthy
```

Use `failure` for one failure or `failures` for a list, and put the injection parameters in `inject`. In a static task, each `inject` map accepts strings and numbers only, so quote boolean parameters as `"true"` or `"false"`. For a [scheduled incident](../benchmarks/scheduling.md), declare each failure and its `inject` map inside `schedule.events` instead; scheduled maps validate directly against the failure's parameter schema and accept unquoted booleans. The [task file examples](../benchmarks/scheduling.md#organize-task-files) show failures, and [Python](../benchmarks/benchmark-configuration.md#run-a-task-from-python) builds the same task in code.

---

The rest of this guide extends the catalog. Start with the part you need.

## Add a network scenario

Add an environment only when no existing scenario covers the topology; many scenarios already take sizes and protocol options, as the [network scenario catalog](../operations/network-scenarios.md) shows. An environment is a `NetworkEnvBase` subclass declared by a `NetEnvSpec`. NIKA discovers it from `src/nika/net_env/<scenario>/scenario.py` on the next command.

1. Create `src/nika/net_env/<scenario>/` with a `scenario.py` declaration and the environment class. Only scenarios with several backends use backend subdirectories.
2. In the class, set `LAB_NAME`, `self.name` and `self.desc`, build the topology, and declare each machine's role with `declare_machine()` before `load_machines()`.
3. Declare sizes, backends, tags and capabilities on the `NetEnvSpec` only. If the scenario has sizes, accept `topo_size` in `__init__`.
4. Reference images by a pinned name: `nika_image("<name>")` for local `nika/*` builds and `repo:tag@sha256:<digest>` for upstream images. Never use a floating tag such as `latest`.
5. Implement `startup_verify_lab()` and `verify_lab()` so NIKA can tell when the environment is ready and healthy.

The following two files connect two office computers on one Ethernet segment. The topology is fixed, so the spec omits `topo_size` and you run it without `-s`. Keep `benchmark_excluded=True` while you develop it. To deploy it, [install Kathará and the NIKA images](../operations/installation.md), including `nika/base`.

Save this as `src/nika/net_env/office_pair/scenario.py`. Keep imports light so that listing scenarios works without the backend installed.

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

Save the deployment and readiness check as `src/nika/net_env/office_pair/lab.py`. The default probe runs from `pc1` to `pc2`, and a probe from either host targets its peer. Startup and full verification share one check because it sends a single ping with a timeout.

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

Run the commands below from the checkout and replace `SESSION_ID` with the ID printed at startup. The first ping receives a reply. After the built-in `link_down` failure, the second ping fails. Close the session even if a check fails.

```shell
uv run nika env list
uv run nika env run office_pair
uv run nika exec --session_id SESSION_ID pc1 "ping -c 1 -W 1 192.0.2.2"
uv run nika failure inject link_down --session_id SESSION_ID --set host_name=pc1 --set intf_name=eth0
uv run nika exec --session_id SESSION_ID pc1 "ping -c 1 -W 1 192.0.2.2"
uv run nika session close --session_id SESSION_ID -y
```

### Extend a scenario

The [DC Clos declaration](../../src/nika/net_env/dc_clos/scenario.py) shows a scenario with two backends and several router platforms. For a second backend, set `backend_bindings` to one `BackendEnvBinding` per backend and keep the scenario ID and its behavior the same across them. Router platforms (images, MCP servers and fault operations) are declared in [`nika.platforms`](../../src/nika/platforms/__init__.py). The [scenario authoring checklist](../../specs/scenario-validation.md#scenario-authoring-checklist) lists every `NetEnvSpec` field and capability adapter.

Keep everything that only this scenario needs in its own directory, and never add the scenario name to a shared list or branch. Failures reach scenario behavior through hooks on the environment class:

- `target_roles()` returns the nodes for each role (`hosts`, `routers`, `web`, `access_routers` and others). Override it when the generic inventory is too broad, for example to exclude guest hosts.
- `default_probe_path()` and `host_probe_path()` return the `ProbePath` for symptom checks: the probe source (`src_host`), the destination address (`dst_ip`), and the host at the other end of the path (`peer_host`). When `dst_ip` belongs to an end host, also set `dst_host` to that host, so a fault on it is probed from `src_host` instead of from the faulty host.
- Capability adapters such as `isp_bgp_capability()` implement the typed protocols in [`nika.net_env.capabilities`](../../src/nika/net_env/capabilities.py), so a failure can query scenario behavior without importing the scenario.

To include a host in [Prometheus telemetry](../operations/network-scenarios.md#which-devices-export-prometheus-metrics), add `"node_metrics"` to its capabilities, for example `capabilities=("linux", "node_metrics")` on `pc1`. The image must provide `prometheus-node-exporter`, `socat` and an iproute2 `ip` with VRF support; `nika/base` includes all three. Check the result with the collector:

```shell
uv run nika env run office_pair --telemetry prometheus
uv run nika exec --session_id SESSION_ID telemetry_collector "curl -s http://127.0.0.1:9090/api/v1/query --data-urlencode 'query=up{job=\"node\"}'"
uv run nika session close --session_id SESSION_ID -y
```

Each entry in `data.result` is one scrape target: `metric.node` names the device and `value[1]` is `"1"` when the last scrape succeeded. With `node_metrics` on `pc1` only, `pc1` appears and `pc2` does not. If `pc1` is missing, find the `telemetry_configured` event in `results/<session_id>/nika.jsonl`. When its `data.unconfigured` list names `pc1`, NIKA could not configure an exporter there; check the image and, on Containerlab, the [management network](../operations/network-scenarios.md#management-network).

## Add an injectable failure

A failure models one root cause and the resource it changes, not a symptom. Place one `Failure` subclass in `src/nika/failures/<failure_domain>/` and keep helpers that several failures share in `src/nika/failures/support/`. The [fault lifecycle contract](../../specs/fault-lifecycle.md) defines registration, compatibility, verification and recovery.

The example below turns off one interface. It checks the interface state, and its [symptom probe](../../specs/fault-lifecycle.md#injection-evidence-and-diagnosis) compares the healthy path with the path after injection. Import the probe functions inside `custom_probes()` so that listing failures stays fast. If the fault always affects only the node named by `host_name`, inherit `HostFailure` instead and omit `root_cause_resources`.

```python
from pydantic import BaseModel, Field

from nika.failures import (
    CustomProbes,
    FailureDomain,
    Failure,
    build_verify_result,
    interface_on,
)
from nika.failures.support.oracle import OraclePlaybook, contains, shell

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

    def oracle_playbook(self, params: MyFaultParams) -> OraclePlaybook:
        host, intf = params.host_name, params.intf_name
        return OraclePlaybook(
            finding=f"{host}:{intf} is operationally down.",
            steps=[
                shell(
                    host,
                    f"ip -d link show dev {intf}",
                    f"Check the operational state of {host}:{intf}.",
                    contains(
                        r"state DOWN|NO-CARRIER",
                        f"{host}:{intf} is operationally down",
                    ),
                    evidence=True,
                ),
            ],
        )

    def recover_fault(self, params: MyFaultParams) -> dict:
        original = getattr(self, "_original_state", None)
        if original not in {"up", "down"}:
            return build_verify_result(self, False, {"error": "Original interface state is unavailable."})
        self.runtime.set_interface_state(params.host_name, params.intf_name, original)
        observed = self.runtime.get_interface_operstate(params.host_name, params.intf_name)
        return build_verify_result(self, observed == original, {"operstate": observed})
```

`MyFault` keeps the original state on the failure object, so call `recover_fault` on the object that injected the failure. Verify the failure and its reference playbook in a running session with your own scenario, device and interface:

```shell
uv run nika failure list
uv run nika failure describe my_fault
uv run nika env run office_pair
uv run nika failure inject my_fault --session_id SESSION_ID --set host_name=pc1 --set intf_name=eth0
uv run nika failure ps --session_id SESSION_ID
uv run nika exec --session_id SESSION_ID pc1 "ping -c 1 -W 1 192.0.2.2"
uv run nika agent run --agent oracle --session_id SESSION_ID
```

Check the verified injection and the failed ping separately. Then check that `results/SESSION_ID/oracle.json` reports `"solved": true`. If it does not, investigate in the running session. Close the session when you are done:

```shell
uv run nika session close --session_id SESSION_ID -y
```

The example is partial. Before a benchmark uses a new failure, complete these steps; [LinkFailure](../../src/nika/failures/link_interface/link.py) is a complete example that targets a cable.

1. Set `BENCHMARK_TARGETS` to `node`, `link` or `canonical`. Use `ctx.rng` for every random choice in `benchmark_inject_params(ctx)`, and make `benchmark_inject_options(ctx, base)` return only [valid targets](../../specs/fault-lifecycle.md#compatibility-and-targets).
2. Implement `oracle_playbook(params)` with the [reference diagnosis](../benchmarks/oracle-solver.md#write-a-playbook-for-a-new-failure).
3. For a failure on a native router, declare the operations that inject and verify the fault in `native_router_operations`, and confirm that the playbook observes the symptom through a tool the agent has on that node.
4. In `recover_fault()`, restore the saved state, read it back, and check that the healthy behavior returns.
5. If the symptom needs traffic, set `SYMPTOM_WORKLOAD` to the workload kind and implement `symptom_workload_target(inject)`, so that generation keeps only targets the environment's traffic exercises.
6. Add the failure entry, with its mechanism and [public evidence](../../specs/fault-lifecycle.md#public-evidence), to [failure-sources.json](../../specs/failure-sources.json), then run `uv run python scripts/failure_sources.py --write-docs` to regenerate the [failure catalog](../../specs/generated/failures/README.md). Run it with `--require-complete` before you open the pull request.

## Generate traffic

Built-in scenarios run [business traffic](../operations/network-scenarios.md#business-traffic) while the incident is live. A new environment is quiet until its `business_workload()` returns a `BusinessWorkload` ([`nika.traffic.workload`](../../src/nika/traffic/workload.py)):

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

- `WorkloadProcess(node, app, command, args)` runs the program `app` from [`nika/traffic/apps/`](../../src/nika/traffic/apps/) on `node` as `/usr/local/bin/<command>`. Agents see the command in `ps`, so choose a neutral name that describes the service. If a process does not stay up, the session fails to start.
- `exercises` lists what the traffic guarantees as `(kind, target)` pairs: `realtime_bulk_contention`, `bulk_download`, `bulk_transit`, `nat_sessions`, `vip_keepalive_sessions` or `fan_in_bursts`. Failures with `SYMPTOM_WORKLOAD` use them to pick targets.
- Keep the load light enough for size `l` and below link saturation, so that ping probes do not read baseline traffic as a fault.

| App | Behavior |
| --- | --- |
| `file_server` | Static HTTP server with a per-connection rate limit (`--rate`); a request can ask for a lower rate with `?rate=` |
| `file_sync` | Downloads URLs in a loop with a random pause; `--parallel` syncs each URL on its own connection |
| `media_peer` | Sends and receives constant-rate RTP over UDP marked DSCP EF, and logs per-stream loss and RFC 3550 jitter |
| `web_service` | HTTP/1.1 service with long-poll, object and upload routes |
| `web_client` | Persistent long-poll or telemetry sessions, parallel page loads and uploads |
| `browser` | Users fetching random URLs over HTTP or HTTPS, resolving names each time |
| `fanout` | Partition/aggregate over UDP: an `aggregator` queries every `worker` at once |
| `api_client` | Calls HTTP APIs on a schedule, opening a new connection per request |
| `object_sync` | Object store (`store`) and backup agent (`backup`) that uploads objects over HTTP |
| `change_window` | Applies a benign FRR configuration edit through `vtysh` from time to time |

Tasks add matrix-driven load with a [background traffic profile](../operations/network-scenarios.md#background-traffic-profiles), which reads only generic environment data. Override `traffic_demands()` to return `{(src_host, dst_host): weight}` when the environment has a measured demand matrix. When endpoint nodes have no Python, list them in `traffic_pod_nodes()` and start their programs in `start_traffic_programs()`, as the Kubernetes environments do. Override `link_symptom_targets(node, intf)` when the default probe path does not cross a link, and `nat_probe_server()` to name the outside server that NAT probes use.

For one-off load during development, use the traffic generators:

```shell
uv run nika traffic run od --all-to-host pc2 --mbps 20 --interval 60
uv run nika traffic run web --pages-min 2 --pages-max 5 --no-loop
```

The `web` generator needs a scenario that defines `web_urls` and web servers. When traffic is the root cause of a fault, keep that logic in the failure class.

## Add benchmark tasks

To run a fault and a healthy control on the two-host example, save this file as `benchmark/my_cases.yaml`:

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

For `failures: [first_failure, second_failure]`, put one parameter map under each failure name in `inject`. Diagnosis starts once all failures are active and verified. To leave an observation interval between failures, give them distinct offsets in [`schedule.events`](../benchmarks/scheduling.md#define-the-tasks-events).

Run one task, then the whole file, with the `mock` agent, which needs no model credentials:

```shell
uv run nika benchmark run office_pair --problem my_fault --set host_name=pc1 --set intf_name=eth0 -a mock
uv run nika benchmark run --config benchmark/my_cases.yaml --result_dir results/my_cases -a mock
```

After you add or change a failure or scenario, regenerate the candidate catalog and the [coverage matrix](../../specs/generated/coverage-matrix.md), and review both diffs:

```shell
uv run nika benchmark generate
uv run python scripts/render_coverage_matrix.py --write-docs
```

If a target you expected is missing, read the printed rejection counts. `no_reference_diagnosis` means the failure's [`oracle_playbook()`](../benchmarks/oracle-solver.md) has no step that shows the fault on that node.

## Check your change

- `uv run nika env list` shows the scenario, and `uv run nika env run <scenario>` creates a session.
- `uv run nika failure describe <failure>` shows the expected parameters, and `uv run nika failure inject <failure> --set ...` verifies.
- `uv run nika benchmark run ... -a mock` completes, and the session directory contains `ground_truth.json`, `run.json`, `nika.jsonl` and the evaluation results.
- When registry or runtime behavior changes, update the failure entry in [failure-sources.json](../../specs/failure-sources.json) and run `uv run python scripts/failure_sources.py --write-docs`, or update the [network scenario catalog](../operations/network-scenarios.md), in the same change.

### Validate device-profile cells

Declared compatibility says a failure should work on an IOS XR, RouterOS or SONiC deployment; a validation run shows that it does. `nika benchmark validate-profiles` picks one representative task per (environment, `device_profile`, failure) cell of the working pool, deploys it, injects the failure, checks the injection and the ground truth, recovers it when the failure supports recovery, and closes the session.

Prepare the vendor images first with the [IOS XR setup](../operations/scenarios/isp-wan-vendor.md#ios-xr-simple-bgp-scenario) or the [RouterOS setup](../operations/scenarios/isp-wan-vendor.md#routeros-simple-bgp-scenario); RouterOS also needs `/dev/kvm`. SONiC cells use the [SONiC virtual switch image](../operations/scenarios/isp-wan-vendor.md#sonic-routers-on-containerlab), which `uv run nika images prepare` downloads. Cells whose image is missing are skipped without a result.

```shell
uv run nika benchmark validate-profiles --list
uv run nika benchmark validate-profiles --native-only
uv run nika benchmark validate-profiles --environment dc_clos --device-profile routeros
uv run nika benchmark validate-profiles --environment min3clos --device-profile sonic
```

| Option | Effect |
| --- | --- |
| `--list` | Print every cell and its last recorded result. |
| `--native-only` | Validate only cells whose representative task targets a native router. |
| `--environment`, `--device-profile`, `--failure` | Validate only the cells of one environment (a scenario, or `isp` for the base ISP scenarios), router platform or failure. |
| `--limit` | Stop after the given number of cells. |
| `--rerun` | Repeat cells that already have a result. |

Results go to `benchmark/working/validation/device_profiles.yaml` as `validated`, `failed` (with the stage and error) or `unsupported`, together with the NIKA commit, image tag and date. Do not edit that file by hand. Cells run one at a time. A run skips cells that already have a result, so an interrupted run resumes where it stopped. A native router takes several minutes to boot, so run validation on demand or nightly rather than for every change. The coverage matrix shows the last result per cell, and `uv run nika benchmark generate --validated-only` keeps IOS XR, RouterOS and SONiC tasks only for validated cells.
