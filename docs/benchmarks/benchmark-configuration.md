# Benchmark configuration reference

This reference helps benchmark operators choose a benchmark release or a working task set and find the resulting artifacts.

Implementation: [`benchmark/`](../../benchmark/) stores matrices and releases; [`workflows/benchmark/`](../../src/nika/workflows/benchmark/) loads and executes them.

Use a task-level `schedule` to control failure injection, recovery, traffic activation, and agent startup. [Incident scheduling](scheduling.md) describes the YAML, timing, and completion rules.

For ad-hoc runs, use a benchmark YAML whose `cases:` list contains relative paths to complete task files, or run one task file directly with `--config`. Each task file defines its scenario, failures, traffic, and schedule. Existing matrices containing only inline tasks remain supported. [Organize task files](scheduling.md#organize-task-files) shows the standard layout.

## Benchmark release runs

`0.2.0` publishes Dev and Test splits with public labels for reproducibility. Its [release README](../../benchmark/releases/0.2.0/README.md) summarizes environment and failure coverage. Use `nika benchmark list --release VERSION --split SPLIT` to list tasks in a release split. Commands below assume the repository's `.venv` is activated (otherwise prefix them with `uv run`).

```shell
nika benchmark list --release 0.2.0 --split test
nika benchmark run --release 0.2.0 --split test --result_dir results/my-run
```

When the run meets the submission prerequisites (including structured submission mode and required trial coverage), publish the result with the [leaderboard submission guide](leaderboard-submission.md#before-you-start). See [Trial outcomes and retries](#trial-outcomes-and-retries) if the run is interrupted or needs repair.

The release sets `defaults.n_trials` in `RELEASE.yaml`, expanding the selected tasks to `selected_tasks × n_trials` deterministic trials. Published releases `0.1.0` and `0.2.0` run the full selected split by default; releases on the current task-slice contract run the mandatory tasks (core fault tasks, [multi-fault tasks](../operations/failures.md#failure-combinations), and healthy control tasks) by default and skip optional [vendor-twin](../../GLOSSARY.md#benchmarks) tasks unless you select them explicitly (see [Optional vendor-twin tasks](#optional-vendor-twin-tasks)). Each `--result_dir` has its own trial slots.

The release manifest, `RELEASE.yaml`, decides which code runs a release. When it has an `engine` block, the release runs on its [benchmark engine](../development/benchmark-contracts.md#b-lifecycle-protocol), a container built from the Git reference in `engine.tag`, so its environments, failures, MCP tools, and scoring stay those of the release as NIKA changes. The first run builds the engine image; `nika engine build <tag>` builds it ahead of time. Firecracker execution and NIKA Remote cannot run these releases yet. A release without an `engine` block, and every ad-hoc run, uses the installed NIKA's code, so its results can change when you update NIKA.

Release `0.1.0` still runs with `--release 0.1.0`. [Run release 0.1.0](../compat/release-0.1.0.md) covers its restored labs and known limitations.

The [versioning policy](../../VERSIONING.md) explains what each component of a release version means and which changes produce a new one.

See [Run layout and artifacts](../operations/cli-reference.md#run-layout-and-artifacts) for the release lock, run metadata, and trial directories.

### Optional vendor-twin tasks

To include vendor twins in a release run, install the images for the target platform. See [Router platform profiles](#router-platform-profiles).

For a leaderboard submission, run the mandatory trials first, then add the vendor twins to the same results directory.

1. Complete the selected split's mandatory trials using the [release run command](#benchmark-release-runs). Use the target release and split in place of the example values and omit `--task-id` selectors.
2. In the same `--result_dir`, rerun that command with `--resume` and one `--task-id` per twin task for each platform you intend to include. Use [the full-platform procedure](../development/benchmark-contracts.md#find-vendor-twin-task-ids) to select the complete set. This invocation runs only the selected twins. Leaderboard packaging requires the mandatory trials from step 1 as well. See [Leaderboard submission](leaderboard-submission.md#before-you-start).

To try an individual twin, rerun the original command with `--resume` and its `--task-id`. Keep any `--run-config`, environment settings, and agent, model, or timeout overrides from that command. Replace any previous task selectors or `--no-resume` flag. This example assumes the original run specified only its release, split, and results directory.

```shell
uv run nika benchmark run --release "${VERSION:?}" --split "${SPLIT:?}" \
  --result_dir "${RESULT_DIR:?same directory as the mandatory run}" --resume \
  --task-id "${TWIN_TASK_ID:?}"
```

## Working matrix

`benchmark/working/` is the in-development matrix. It has two parts: the full executable pool and a coverage-selected runnable subset.

`benchmark/working/pool/` is the executable case space derived from the live problem and scenario registries. Each YAML under that directory is one failure group, tested multi-fault combination, or healthy baseline for a specific scenario. Failure files list one flat executable row per `cases` entry. Healthy candidates contain one deployable baseline per variant and no injection.

Generate or refresh the pool, then run it as the default config or an explicit path:

```bash
nika benchmark generate
nika benchmark run
nika benchmark run --config benchmark/working/pool
```

The runner loads each catalog case as an executable row before creating trials. It recomputes ground truth during injection and checks it against the materialized `root_causes`. `candidate_option_id` is derived at load time from the normalized row; resume and release identity use `benchmark_row_fingerprint` (canonical scenario, problem, deployment, injection, traffic, and authored schedule fields).

### Pool schema

Pool files live at `working/pool/{scenario}/{fault_type}.yaml`, plus `combinations/{name}.yaml` and `healthy.yaml`. There is no separate manifest file; loaders scan the pool directory.

Failure group files use `scenario` → `failure` → `cases`. Each task carries the deploy profile (`topo_size`, optional [`telemetry`](../operations/network-scenarios.md#telemetry), optional [`traffic`](../operations/network-scenarios.md#background-traffic-profiles), for base ISP scenarios `igp` / `bgp_mode` / `backend` / `device_profile`, and `device_profile` for other environments with native router profiles), scalar `inject`, and materialized `root_causes` in the same shape as benchmark release tasks. A row without `device_profile` deploys the environment's default routers, including native routers in vendor-specific environments.

```yaml
scenario:
  name: campus_lan
failure:
  fault_type: link_down
  cases:
    - topo_size: s
      inject:
        host_name: backend_web_0
        intf_name: eth0
      root_causes:
        - resource:
            kind: link
            name: backend_web_0:eth0--backend_web_1:eth0--backend_web_2:eth0--load_balancer:eth1
          fault_type: link_down
    - topo_size: s
      inject:
        host_name: dhcp_server
        intf_name: eth0
      root_causes:
        - resource:
            kind: link
            name: dhcp_server:eth0--server_access_router:eth6
          fault_type: link_down
```

Combination files hold the tested [multi-fault tasks](../operations/failures.md#failure-combinations) of one catalog combination in one scenario. They use `scenario` → `combination` → `name`, `failures`, and `cases`. Each task carries its deploy profile, every telemetry kind, and either an `inject` map keyed by failure or a `schedule` when the failures are timed, plus the joint `root_causes`. A failure placed twice uses `failure[1]` and `failure[2]` keys in `inject`.

```yaml
scenario:
  name: campus_lan
combination:
  name: redundant_links_both_lost
  failures:
    - link_down
    - link_down
  cases:
    - topo_size: s
      inject:
        link_down[1]:
          host_name: router_core_1
          intf_name: eth1
        link_down[2]:
          host_name: router_core_1
          intf_name: eth0
      root_causes: [...]
```

Healthy files use one `healthy.yaml` per scenario with deploy variants:

```yaml
scenario:
  name: campus_lan
healthy:
  variants:
    - topo_size: s
    - topo_size: m
```

### Router platform profiles

The pool also carries cases whose routers run IOS XR (`device_profile: iosxr`) or RouterOS (`device_profile: routeros`). The generator expands each environment that declares these profiles: `dc_clos`, `campus_lan`, `enterprise_branch` and the base ISP scenarios. It adds them only at size `s` (for ISP scenarios, topology tier `s`), within the sizes the environment supports, so no case needs a large native lab. Each profile gets its own healthy variant.

Containerlab environments run SR Linux by default and also carry SONiC rows (`device_profile: sonic`): `min3clos` and the base ISP scenarios within the [Containerlab ISP size cap](../operations/network-scenarios.md#sndlib-isp-scenarios) (11 SR Linux routers or 55 SONiC routers). SONiC rows include only failures supported by the deployed environment and protocol, with an eligible target and the required router operations.

```yaml
scenario:
  name: dc_clos
failure:
  fault_type: bgp_asn_misconfig
  cases:
    - topo_size: s
      device_profile: iosxr
      inject:
        host_name: spine_1
      root_causes:
        - resource:
            kind: node
            node: spine_1
          fault_type: bgp_asn_misconfig
```

A case targets a native router only when the failure can run there. A failure declares the native router operations it needs in `native_router_operations`, and each vendor provider implements a set of operations (see [Create benchmark tasks](../development/creating-benchmark-tasks.md#add-an-injectable-failure)). Other targets stay on FRR and Linux nodes. In `dc_clos`, `campus_lan` and `enterprise_branch` only some router roles convert, so many cases of these profiles target FRR routers and hosts in a mixed-vendor lab. Ground truth names NIKA nodes and Linux interface names, as for FRR rows.

Compatibility also requires a backend supported by both the failure and the environment. For failures with a minimum path bandwidth-delay product (BDP), generation checks any declared nominal RTT and profile bandwidth limit. The shipped RouterOS CHR profile uses the [free license's 1 Mbps per-interface limit](https://help.mikrotik.com/docs/spaces/ROS/pages/18350234/Cloud%2BHosted%2BRouter%2BCHR), so the enterprise WAN's designed 80 ms RTT cannot provide the 64 KiB BDP required by `tcp_receive_window_limited`. The pool excludes that deployment; runtime calibration still checks the actual flow before changing receiver buffers.

`ProblemBase.is_compatible(scenario, device_profile)` and `runs_on_device_profile` record this compatibility; the coverage matrix below shows it per environment and profile, with the last result of `nika benchmark validate-profiles` (see [Validate device-profile cells](../development/creating-benchmark-tasks.md#validate-device-profile-cells)). `nika benchmark generate --validated-only` keeps IOS XR, RouterOS and SONiC rows only for validated cells.

IOS XR and RouterOS rows need licensed vendor images (`./scripts/install.sh --with-vendor-images`). SONiC rows need no license. `uv run nika images prepare` downloads the SONiC image. See [Batch run options](../operations/cli-reference.md#batch-run-options) for concurrency limits.

The working pool includes IOS XR and RouterOS rows, and candidate splits can include these platforms as optional vendor twins. `nika benchmark select` and published releases `0.1.0` and `0.2.0` exclude rows that need licensed images. To include an optional licensed vendor twin in a release run, select it with `--task-id`.

For native execution, NIKA checks for licensed router images before deploying a task with `nika case run`, a local ad-hoc batch, or a task-based benchmark release with image checks enabled. A missing image stops these runs and lists the affected rows by environment and platform. The positional `nika benchmark run SCENARIO` path goes straight to deployment. Firecracker release runs use the routers in their environment images. See [Execution modes](../development/benchmark-contracts.md#container-sessions-and-supported-execution-modes) for benchmark engine compatibility.

Choose which rows a pool run includes.

```shell
nika benchmark run --config benchmark/working/pool --skip-licensed            # openly available images only
nika benchmark run --config benchmark/working/pool --device-profile routeros  # RouterOS rows only
```

`--device-profile` is repeatable. An explicit `device_profile` takes precedence. Otherwise Containerlab rows count as `nokia_srlinux`, and other rows use the environment's uniquely declared native platform, with `frr` as the fallback. For example, `routeros_simple_bgp` rows count as `routeros` even without the field.

Paths follow `working/pool/{scenario}/{fault_type}.yaml`, `working/pool/{scenario}/combinations/{name}.yaml`, and `working/pool/{scenario}/healthy.yaml`. Scenarios meant for tests only, such as `iosxr_simple_bgp`, are excluded from generation.

### Selected cases

The pool is the full executable space. A coverage-guided selector writes a compact subset to `benchmark/working/cases.yaml` (selection runs the pool audit gate unless `--skip-audit` is set). Tested multi-fault tasks that need no licensed images are copied unsampled, with `slice: multi_fault` and the name of their catalog `combination`:

```bash
nika benchmark select
```

| Artifact | Role |
|----------|------|
| `benchmark/working/cases.yaml` | Selected flat `cases:` matrix |

Run the selected matrix with:

```bash
nika benchmark run --config benchmark/working/cases.yaml
```

## Trial outcomes and retries

### Resume an incomplete run

Rerun your original benchmark command with the same `--result_dir` and `--resume` to retry incomplete slots. This also clears completed `score_status=infra_error` slots while other selected trials remain pending. If you need the original trace after a crash, inspect it before retrying because a retry can replace that trial's `trials/{task_id}__tNN/` directory and logs.

```shell
nika benchmark run --release 0.2.0 --split test --result_dir results/my-run --resume
```

For optional vendor twins, include their `--task-id` selectors so the affected slots are selected for recovery. See [Optional vendor-twin tasks](#optional-vendor-twin-tasks).

### Rerun an isolated completed `infra_error` slot

If no selected slots remain pending, `--resume` and automatic retry passes stop even when completed trials still carry `score_status=infra_error`. Find the failed trial's full directory name under `results/my-run/trials/`, set `FAILED_TRIAL_ID` to that directory name, and rerun your original benchmark command (keeping the same agent, model, timeout, and other run-identity settings, since NIKA rejects reusing `--result_dir` with different identity settings):

> [!WARNING]
> `--no-resume` deletes and replaces every selected trial. Remove all existing `--task-id` flags from your original command and pass the failed trial's full directory name as the sole `--task-id` value.

```shell
nika benchmark run --release 0.2.0 --split test --result_dir results/my-run \
  --no-resume --task-id "${FAILED_TRIAL_ID:?set to a failed directory name under results/my-run/trials/}"
```

See [`nika benchmark` batch options](../operations/cli-reference.md#batch-run-options) for the conditions that govern `--resume`, `--no-resume`, `--retry-passes`, `--continue-on-error`, `--abort-on-error`, `--case-timeout`, `agent.timeout_sec`, and outcome classification, and [Trial `score_status`](root-cause-evaluation.md#trial-score_status) for scoring and leaderboard validation.

### Troubleshoot a worker crash

Look in `worker-crashes/{trial_dirname}.json` under the results directory for the exit code, signal number, and last logged error when available. This report survives cleanup. NIKA also records the details as `worker_crash` in a usable trial `run.json`.

### Recover from an endpoint outage

If the model endpoint fails repeatedly, NIKA stops starting new trials. It resumes automatically when the endpoint answers a recovery probe or an active trial finishes with `success` or `agent_failed`. Recovery probes can incur provider charges and can run while other trials are active.

When the recovery deadline expires, NIKA stops the batch and signals active parallel workers to clean up. After the endpoint recovers, `--resume` can retry both interrupted trials and trials that were still queued. See [Resume an incomplete run](#resume-an-incomplete-run) and the `benchmark:` settings in [`config/nika.example.yaml`](../../config/nika.example.yaml).

## Tags

Scenarios and failures declare capability `TAGS`. A failure may run on a scenario when every problem tag is present on the scenario (`problem.TAGS ⊆ scenario.TAGS`) and `COMPATIBLE_COLUMNS`, when set, admits that scenario/profile. The generator then applies semantic target enumeration and case validation. Tag compatibility alone does not put an invalid target in the catalog.

### Tag meanings

| Tag | Meaning |
|-----|---------|
| `arp` | ARP / L2 neighbor resolution present |
| `bgp` | BGP routing (FRR or equivalent) |
| `coredns` | Kubernetes CoreDNS service |
| `clos` | Clos / leaf-spine style fabric |
| `containerlab` | Containerlab backend (not Kathara) |
| `dhcp` | DHCP server / clients in the lab |
| `dns` | DNS server / resolver path |
| `fabric` | Multi-switch fabric topology |
| `fat-tree` | Fat-tree underlay (k8s lab) |
| `frr` | FRRouting daemons on routers |
| `http` | HTTP / web service endpoints |
| `icmp` | ICMP reachability usable for diagnosis |
| `ingress` | Kubernetes ingress path |
| `inference` | LLM inference workload (llmd) |
| `int` | P4 In-band Network Telemetry |
| `k3s` | Lightweight Kubernetes (k3s) |
| `k8s_control_plane` | Kubernetes control-plane access |
| `k8s_storage` | Kubernetes storage workloads |
| `k8s_workload` | Kubernetes application workloads |
| `kube_proxy` | Kubernetes Service routing via kube-proxy |
| `kubernetes` | Kubernetes control/data plane |
| `link` | Controllable L2/L3 links (down, flap, QoS, …) |
| `llm` | LLM-serving scenario features |
| `load_balancer` | Load-balancer node/service |
| `mac` | MAC addressing / L2 identity |
| `metallb` | MetalLB service advertisement |
| `mpls` | P4 MPLS label stack |
| `network_policy` | Kubernetes NetworkPolicy enforcement |
| `ospf` | OSPF intradomain routing |
| `p4` | BMv2 / P4 switches |
| `p4_runtime` | P4Runtime southbound (`simple_switch_grpc`, ActionSelector) |
| `pc` | End hosts (PCs) that can be misconfigured |
| `rpki` | RPKI origin validation (Routinator RTR and VRP-based ROV) |
| `sdn` | SDN controller + OpenFlow switches |
| `srl` | Nokia SR Linux NOS, the default Containerlab router platform; `device_profile: sonic` runs SONiC instead |
| `vpn` | VPN membership / tunnels |
| `web` | Web-tier services (alias capability for HTTP labs) |

### Scenario tags

| Scenario | Tags |
|----------|------|
| `campus_lan` | `arp`, `dhcp`, `dns`, `frr`, `http`, `icmp`, `link`, `load_balancer`, `mac`, `ospf`, `pc`, `web` |
| `dc_clos` | `arp`, `bgp`, `dns`, `frr`, `http`, `icmp`, `link`, `mac`, `pc` |
| `enterprise_branch` | `arp`, `bgp`, `frr`, `http`, `icmp`, `link`, `mac`, `pc`, `vpn` |
| `isp_*` (base SNDlib) | `bgp`, `containerlab`, `frr`, `icmp`, `igp`, `isis`, `isp`, `link`, `ospf`, `sndlib`, `srl` |
| `isp_abilene_ebgp_rpki` / `isp_geant_ebgp_rpki` | `bgp`, `ebgp`, `frr`, `icmp`, `igp`, `isp`, `link`, `ospf`, `rpki`, `sndlib` |
| `isp_abilene_ebgp_rtbh` / `isp_dfn-bwin_ebgp_rtbh` | `bgp`, `ebgp`, `frr`, `icmp`, `igp`, `isp`, `link`, `ospf`, `rtbh`, `sndlib` |
| `k8s_lab` | `arp`, `bgp`, `coredns`, `fat-tree`, `frr`, `icmp`, `ingress`, `k3s`, `k8s_control_plane`, `k8s_storage`, `k8s_workload`, `kube_proxy`, `kubernetes`, `link`, `mac`, `metallb`, `network_policy`, `pc` |
| `llmd_lab` | `arp`, `coredns`, `http`, `icmp`, `inference`, `k3s`, `k8s_control_plane`, `kube_proxy`, `kubernetes`, `link`, `llm`, `mac`, `metallb`, `network_policy`, `pc` |
| `min3clos` | `bgp`, `clos`, `containerlab`, `fabric`, `link`, `srl` |
| `p4_dc_fabric` | `arp`, `http`, `icmp`, `link`, `mac`, `p4`, `p4_runtime`, `pc` |
| `p4_dc_gateway` | `arp`, `ecn`, `flow_tracking`, `http`, `icmp`, `int`, `link`, `mac`, `p4`, `p4_runtime`, `pc`, `queue`, `telemetry` |
| `sdn_l3_clos` | `arp`, `http`, `icmp`, `link`, `mac`, `pc`, `sdn` |

## Generation statistics

The generator prints group, concrete option, failure, scenario, healthy, and rejection counts to stdout.

## Published releases

Published benchmark releases keep their flat `cases:` files and remain independent from candidate generation. Release `0.1.0` includes its original environments, listed in [Where each case runs](../compat/release-0.1.0.md#where-each-case-runs).

Configurations and task labels accept `frr_service_down` as an alias for `routing_service_down`. Published releases `0.1.0` and `0.2.0` retain `frr_service_down` in their tasks, ground truth, and RCA candidates, with its original description.

## Coverage matrix (scenario × failure)

Cells mark **capability**. A failure is compatible when its tags and deploy constraints match the scenario and ISP `topo`/`igp`/`bgp_mode` profile. Candidate generation then validates semantic inject targets. Release membership comes from `benchmark/releases/0.2.0/` (dev + test).

Each table has two header rows: scenario, then config (when the scenario has more than one). Cells: blank = incompatible, `○` = compatible, `●` = compatible and in release `0.2.0`. Tables are split by failure subsystem.

Regenerate after registry or TAGS changes:

```shell
uv run python scripts/render_coverage_matrix.py --write-docs
```

### Link & Interface

<table>
<thead>
<tr>
<th rowspan="2">Failure</th>
<th rowspan="2">campus</th>
<th rowspan="2">clos</th>
<th rowspan="2">enterprise</th>
<th rowspan="2">iosxr_simple_bgp</th>
<th colspan="4">isp_abilene</th>
<th rowspan="2">isp_abilene_ebgp_rpki</th>
<th rowspan="2">isp_abilene_ebgp_rtbh</th>
<th rowspan="2">isp_dfn-bwin_ebgp_rtbh</th>
<th colspan="4">isp_france</th>
<th rowspan="2">isp_geant_ebgp_rpki</th>
<th colspan="4">isp_pioro40</th>
<th rowspan="2">k8s</th>
<th rowspan="2">llmd</th>
<th rowspan="2">min3clos</th>
<th rowspan="2">p4_dc_fabric</th>
<th rowspan="2">p4_dc_gateway</th>
<th rowspan="2">routeros_simple_bgp</th>
<th rowspan="2">sdn_l3_clos</th>
</tr>
<tr>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
</tr>
</thead>
<tbody>
<tr>
<td><code>link_capacity_bottleneck</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
</tr>
<tr>
<td><code>link_detach</code></td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
</tr>
<tr>
<td><code>link_down</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
</tr>
<tr>
<td><code>link_flap</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">●</td>
</tr>
<tr>
<td><code>link_packet_corruption</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
</tr>
<tr>
<td><code>silent_egress_packet_loss</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
</tr>
</tbody>
</table>

### Routing & Control Plane

<table>
<thead>
<tr>
<th rowspan="2">Failure</th>
<th rowspan="2">campus</th>
<th rowspan="2">clos</th>
<th rowspan="2">enterprise</th>
<th rowspan="2">iosxr_simple_bgp</th>
<th colspan="4">isp_abilene</th>
<th rowspan="2">isp_abilene_ebgp_rpki</th>
<th rowspan="2">isp_abilene_ebgp_rtbh</th>
<th rowspan="2">isp_dfn-bwin_ebgp_rtbh</th>
<th colspan="4">isp_france</th>
<th rowspan="2">isp_geant_ebgp_rpki</th>
<th colspan="4">isp_pioro40</th>
<th rowspan="2">k8s</th>
<th rowspan="2">llmd</th>
<th rowspan="2">min3clos</th>
<th rowspan="2">p4_dc_fabric</th>
<th rowspan="2">p4_dc_gateway</th>
<th rowspan="2">routeros_simple_bgp</th>
<th rowspan="2">sdn_l3_clos</th>
</tr>
<tr>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
</tr>
</thead>
<tbody>
<tr>
<td><code>bgp_address_family_not_activated</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>bgp_asn_misconfig</code></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>bgp_blackhole_community_leak</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>bgp_max_prefix_exceeded</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>bgp_md5_password_mismatch</code></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
</tr>
<tr>
<td><code>bgp_missing_route_advertisement</code></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>bgp_prefix_list_length_mismatch</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>bgp_rpki_invalid_route_leak</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>bgp_session_policy_missing</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>bgp_ttl_security_mismatch</code></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
</tr>
<tr>
<td><code>isis_authentication_mismatch</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>isis_circuit_level_mismatch</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>isis_metric_style_mismatch</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>ospf_area_misconfiguration</code></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>ospf_area_range_suppression</code></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>ospf_duplicate_router_id</code></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>ospf_hello_interval_mismatch</code></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>ospf_neighbor_missing</code></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>ospf_network_type_mismatch</code></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>ospf_stub_area_mismatch</code></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>routing_service_down</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>vrf_route_target_mismatch</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
</tbody>
</table>

### Forwarding, Encapsulation & Policy

<table>
<thead>
<tr>
<th rowspan="2">Failure</th>
<th rowspan="2">campus</th>
<th rowspan="2">clos</th>
<th rowspan="2">enterprise</th>
<th rowspan="2">iosxr_simple_bgp</th>
<th colspan="4">isp_abilene</th>
<th rowspan="2">isp_abilene_ebgp_rpki</th>
<th rowspan="2">isp_abilene_ebgp_rtbh</th>
<th rowspan="2">isp_dfn-bwin_ebgp_rtbh</th>
<th colspan="4">isp_france</th>
<th rowspan="2">isp_geant_ebgp_rpki</th>
<th colspan="4">isp_pioro40</th>
<th rowspan="2">k8s</th>
<th rowspan="2">llmd</th>
<th rowspan="2">min3clos</th>
<th rowspan="2">p4_dc_fabric</th>
<th rowspan="2">p4_dc_gateway</th>
<th rowspan="2">routeros_simple_bgp</th>
<th rowspan="2">sdn_l3_clos</th>
</tr>
<tr>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
</tr>
</thead>
<tbody>
<tr>
<td><code>arp_acl_block</code></td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
</tr>
<tr>
<td><code>bgp_acl_block</code></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
</tr>
<tr>
<td><code>bmv2_switch_down</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>device_flow_blackhole</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
</tr>
<tr>
<td><code>device_forwarding_packet_corruption</code></td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
</tr>
<tr>
<td><code>dns_port_blocked</code></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>flow_rule_loop</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
</tr>
<tr>
<td><code>flow_rule_shadowing</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
</tr>
<tr>
<td><code>host_static_blackhole</code></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
</tr>
<tr>
<td><code>http_acl_block</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center">○</td>
</tr>
<tr>
<td><code>icmp_acl_block</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center">○</td>
</tr>
<tr>
<td><code>icmp_frag_needed_filter_misconfiguration</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>int_insufficient_mtu_headroom</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>k8s_networkpolicy_deny</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>k8s_vxlan_neighbor_stale</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>mtu_mismatch</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>ospf_acl_block</code></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>p4_action_selector_member_misconfig</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>p4_ecmp_group_member_missing</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>p4_table_entry_misconfig</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>p4_table_entry_missing</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>p4_table_resource_exhaustion</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>p4_tcam_entry_corruption</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>p4runtime_partial_write</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>p4runtime_pipeline_mismatch</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>rib_fib_inconsistency</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>vrf_dscp_remarking</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>wireguard_allowed_ips_misconfiguration</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>wireguard_peer_key_misconfiguration</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
</tbody>
</table>

### Service Networking

<table>
<thead>
<tr>
<th rowspan="2">Failure</th>
<th rowspan="2">campus</th>
<th rowspan="2">clos</th>
<th rowspan="2">enterprise</th>
<th rowspan="2">iosxr_simple_bgp</th>
<th colspan="4">isp_abilene</th>
<th rowspan="2">isp_abilene_ebgp_rpki</th>
<th rowspan="2">isp_abilene_ebgp_rtbh</th>
<th rowspan="2">isp_dfn-bwin_ebgp_rtbh</th>
<th colspan="4">isp_france</th>
<th rowspan="2">isp_geant_ebgp_rpki</th>
<th colspan="4">isp_pioro40</th>
<th rowspan="2">k8s</th>
<th rowspan="2">llmd</th>
<th rowspan="2">min3clos</th>
<th rowspan="2">p4_dc_fabric</th>
<th rowspan="2">p4_dc_gateway</th>
<th rowspan="2">routeros_simple_bgp</th>
<th rowspan="2">sdn_l3_clos</th>
</tr>
<tr>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
</tr>
</thead>
<tbody>
<tr>
<td><code>k8s_clusterip_routing_broken</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>k8s_ingress_class_mismatch</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>k8s_ingress_rate_limit_misconfig</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>k8s_service_selector_mismatch</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>k8s_service_target_port_mismatch</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>lb_advertisement_missing</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>lb_connection_state_exhaustion</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>lb_pending_connection_update_race</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>load_balancer_overload</code></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>nat_mapping_removed_without_drain</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>snat_port_pool_exhaustion</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
</tbody>
</table>

### Management & Orchestration Plane

<table>
<thead>
<tr>
<th rowspan="2">Failure</th>
<th rowspan="2">campus</th>
<th rowspan="2">clos</th>
<th rowspan="2">enterprise</th>
<th rowspan="2">iosxr_simple_bgp</th>
<th colspan="4">isp_abilene</th>
<th rowspan="2">isp_abilene_ebgp_rpki</th>
<th rowspan="2">isp_abilene_ebgp_rtbh</th>
<th rowspan="2">isp_dfn-bwin_ebgp_rtbh</th>
<th colspan="4">isp_france</th>
<th rowspan="2">isp_geant_ebgp_rpki</th>
<th colspan="4">isp_pioro40</th>
<th rowspan="2">k8s</th>
<th rowspan="2">llmd</th>
<th rowspan="2">min3clos</th>
<th rowspan="2">p4_dc_fabric</th>
<th rowspan="2">p4_dc_gateway</th>
<th rowspan="2">routeros_simple_bgp</th>
<th rowspan="2">sdn_l3_clos</th>
</tr>
<tr>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
</tr>
</thead>
<tbody>
<tr>
<td><code>k8s_coredns_forward_loop</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>k8s_deployment_replicas_zero</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>k8s_node_noexecute_taint</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>k8s_readiness_probe_misconfig</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>k8s_worker_apiserver_partition</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>sdn_controller_crash</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
</tr>
<tr>
<td><code>southbound_port_block</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
</tr>
<tr>
<td><code>southbound_port_mismatch</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
</tr>
<tr>
<td><code>switch_datapath_id_conflict</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
</tr>
</tbody>
</table>

### Addressing, Neighbor & Naming

<table>
<thead>
<tr>
<th rowspan="2">Failure</th>
<th rowspan="2">campus</th>
<th rowspan="2">clos</th>
<th rowspan="2">enterprise</th>
<th rowspan="2">iosxr_simple_bgp</th>
<th colspan="4">isp_abilene</th>
<th rowspan="2">isp_abilene_ebgp_rpki</th>
<th rowspan="2">isp_abilene_ebgp_rtbh</th>
<th rowspan="2">isp_dfn-bwin_ebgp_rtbh</th>
<th colspan="4">isp_france</th>
<th rowspan="2">isp_geant_ebgp_rpki</th>
<th colspan="4">isp_pioro40</th>
<th rowspan="2">k8s</th>
<th rowspan="2">llmd</th>
<th rowspan="2">min3clos</th>
<th rowspan="2">p4_dc_fabric</th>
<th rowspan="2">p4_dc_gateway</th>
<th rowspan="2">routeros_simple_bgp</th>
<th rowspan="2">sdn_l3_clos</th>
</tr>
<tr>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
</tr>
</thead>
<tbody>
<tr>
<td><code>dhcp_missing_subnet</code></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>dhcp_service_down</code></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>dns_lookup_latency</code></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>dns_record_error</code></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>dns_service_down</code></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>host_incorrect_dns</code></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>host_incorrect_gateway</code></td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>host_incorrect_ip</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center">○</td>
</tr>
<tr>
<td><code>host_incorrect_netmask</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>host_ip_conflict</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
</tr>
<tr>
<td><code>host_missing_ip</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
</tr>
<tr>
<td><code>k8s_coredns_isolated</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>mac_address_conflict</code></td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
</tr>
</tbody>
</table>

### Endpoint & Application

<table>
<thead>
<tr>
<th rowspan="2">Failure</th>
<th rowspan="2">campus</th>
<th rowspan="2">clos</th>
<th rowspan="2">enterprise</th>
<th rowspan="2">iosxr_simple_bgp</th>
<th colspan="4">isp_abilene</th>
<th rowspan="2">isp_abilene_ebgp_rpki</th>
<th rowspan="2">isp_abilene_ebgp_rtbh</th>
<th rowspan="2">isp_dfn-bwin_ebgp_rtbh</th>
<th colspan="4">isp_france</th>
<th rowspan="2">isp_geant_ebgp_rpki</th>
<th colspan="4">isp_pioro40</th>
<th rowspan="2">k8s</th>
<th rowspan="2">llmd</th>
<th rowspan="2">min3clos</th>
<th rowspan="2">p4_dc_fabric</th>
<th rowspan="2">p4_dc_gateway</th>
<th rowspan="2">routeros_simple_bgp</th>
<th rowspan="2">sdn_l3_clos</th>
</tr>
<tr>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
</tr>
</thead>
<tbody>
<tr>
<td><code>receiver_resource_contention</code></td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">○</td>
</tr>
<tr>
<td><code>sender_resource_contention</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center">●</td>
</tr>
<tr>
<td><code>tls_certificate_expired</code></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
</tbody>
</table>

### Traffic, Queueing & Resource

<table>
<thead>
<tr>
<th rowspan="2">Failure</th>
<th rowspan="2">campus</th>
<th rowspan="2">clos</th>
<th rowspan="2">enterprise</th>
<th rowspan="2">iosxr_simple_bgp</th>
<th colspan="4">isp_abilene</th>
<th rowspan="2">isp_abilene_ebgp_rpki</th>
<th rowspan="2">isp_abilene_ebgp_rtbh</th>
<th rowspan="2">isp_dfn-bwin_ebgp_rtbh</th>
<th colspan="4">isp_france</th>
<th rowspan="2">isp_geant_ebgp_rpki</th>
<th colspan="4">isp_pioro40</th>
<th rowspan="2">k8s</th>
<th rowspan="2">llmd</th>
<th rowspan="2">min3clos</th>
<th rowspan="2">p4_dc_fabric</th>
<th rowspan="2">p4_dc_gateway</th>
<th rowspan="2">routeros_simple_bgp</th>
<th rowspan="2">sdn_l3_clos</th>
</tr>
<tr>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
</tr>
</thead>
<tbody>
<tr>
<td><code>incast_traffic_network_limitation</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>overlay_qos_ef_undersized</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>p4_ecn_threshold_misconfiguration</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>tcp_receive_window_limited</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
</tbody>
</table>

### Security

<table>
<thead>
<tr>
<th rowspan="2">Failure</th>
<th rowspan="2">campus</th>
<th rowspan="2">clos</th>
<th rowspan="2">enterprise</th>
<th rowspan="2">iosxr_simple_bgp</th>
<th colspan="4">isp_abilene</th>
<th rowspan="2">isp_abilene_ebgp_rpki</th>
<th rowspan="2">isp_abilene_ebgp_rtbh</th>
<th rowspan="2">isp_dfn-bwin_ebgp_rtbh</th>
<th colspan="4">isp_france</th>
<th rowspan="2">isp_geant_ebgp_rpki</th>
<th colspan="4">isp_pioro40</th>
<th rowspan="2">k8s</th>
<th rowspan="2">llmd</th>
<th rowspan="2">min3clos</th>
<th rowspan="2">p4_dc_fabric</th>
<th rowspan="2">p4_dc_gateway</th>
<th rowspan="2">routeros_simple_bgp</th>
<th rowspan="2">sdn_l3_clos</th>
</tr>
<tr>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
<th>isis</th>
<th>ospf</th>
<th>ibgp_rr</th>
<th>ebgp</th>
</tr>
</thead>
<tbody>
<tr>
<td><code>arp_cache_poisoning</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">●</td>
</tr>
<tr>
<td><code>bgp_hijacking</code></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>dhcp_spoofed_dns</code></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>dhcp_spoofed_gateway</code></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>dhcp_spoofed_subnet</code></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>tcp_syn_flood_attack</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>web_dos_attack</code></td>
<td align="center">○</td>
<td align="center">●</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center">●</td>
</tr>
</tbody>
</table>

### Native router profiles

IOS XR and RouterOS deployments of the environments that declare them (`isp` stands for every base ISP scenario). Blank = incompatible, `◆` = the failure also targets the profile's routers (its `native_router_operations` are all implemented by the vendor provider), `○` = it targets only the FRR/Linux nodes of the deployment, which may have none when every router converts. A suffix shows the last execution result from `benchmark/working/validation/device_profiles.yaml`: `✓` validated, `✗` failed, `–` unsupported; no suffix = not run.

<table>
<thead>
<tr>
<th rowspan="2">Failure</th>
<th colspan="2">campus</th>
<th colspan="2">clos</th>
<th colspan="2">enterprise</th>
<th colspan="2">isp</th>
</tr>
<tr>
<th>iosxr</th>
<th>routeros</th>
<th>iosxr</th>
<th>routeros</th>
<th>iosxr</th>
<th>routeros</th>
<th>iosxr</th>
<th>routeros</th>
</tr>
</thead>
<tbody>
<tr>
<td><code>link_capacity_bottleneck</code></td>
<td align="center">◆</td>
<td align="center">◆</td>
<td align="center">◆</td>
<td align="center">◆</td>
<td align="center">◆✗</td>
<td align="center">◆✓</td>
<td align="center">◆</td>
<td align="center">◆</td>
</tr>
<tr>
<td><code>link_detach</code></td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✗</td>
<td align="center">◆✓</td>
</tr>
<tr>
<td><code>link_down</code></td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
</tr>
<tr>
<td><code>link_flap</code></td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆</td>
</tr>
<tr>
<td><code>link_packet_corruption</code></td>
<td align="center">◆✓</td>
<td align="center"></td>
<td align="center">◆✓</td>
<td align="center"></td>
<td align="center">◆✓</td>
<td align="center"></td>
<td align="center">◆✓</td>
<td align="center"></td>
</tr>
<tr>
<td><code>bgp_address_family_not_activated</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆</td>
<td align="center"></td>
<td align="center">◆</td>
<td align="center"></td>
<td align="center">◆</td>
</tr>
<tr>
<td><code>bgp_asn_misconfig</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
</tr>
<tr>
<td><code>bgp_max_prefix_exceeded</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆</td>
<td align="center">◆</td>
</tr>
<tr>
<td><code>bgp_md5_password_mismatch</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆</td>
<td align="center">◆</td>
<td align="center">◆</td>
<td align="center">◆</td>
<td align="center">◆</td>
<td align="center">◆</td>
</tr>
<tr>
<td><code>bgp_missing_route_advertisement</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
</tr>
<tr>
<td><code>bgp_prefix_list_length_mismatch</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">◆</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>bgp_session_policy_missing</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆</td>
<td align="center">◆</td>
<td align="center">◆</td>
<td align="center">◆</td>
<td align="center">◆</td>
<td align="center">◆</td>
</tr>
<tr>
<td><code>bgp_ttl_security_mismatch</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆</td>
<td align="center">○</td>
<td align="center">◆</td>
<td align="center">○</td>
<td align="center">◆</td>
<td align="center">○</td>
</tr>
<tr>
<td><code>isis_authentication_mismatch</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆</td>
<td align="center">○</td>
</tr>
<tr>
<td><code>isis_circuit_level_mismatch</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆</td>
<td align="center">◆</td>
</tr>
<tr>
<td><code>isis_metric_style_mismatch</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆</td>
<td align="center">◆</td>
</tr>
<tr>
<td><code>ospf_area_misconfiguration</code></td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆</td>
<td align="center">◆✓</td>
</tr>
<tr>
<td><code>ospf_area_range_suppression</code></td>
<td align="center">◆</td>
<td align="center">◆</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>ospf_duplicate_router_id</code></td>
<td align="center">◆</td>
<td align="center">◆</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆</td>
<td align="center">◆</td>
</tr>
<tr>
<td><code>ospf_hello_interval_mismatch</code></td>
<td align="center">◆</td>
<td align="center">◆</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆</td>
<td align="center">◆</td>
</tr>
<tr>
<td><code>ospf_neighbor_missing</code></td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆✗</td>
<td align="center">◆✓</td>
</tr>
<tr>
<td><code>ospf_network_type_mismatch</code></td>
<td align="center">○</td>
<td align="center">◆</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">◆</td>
</tr>
<tr>
<td><code>ospf_stub_area_mismatch</code></td>
<td align="center">◆</td>
<td align="center">◆</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>routing_service_down</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○</td>
</tr>
<tr>
<td><code>vrf_route_target_mismatch</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○</td>
<td align="center">◆</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>arp_acl_block</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>bgp_acl_block</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
</tr>
<tr>
<td><code>device_flow_blackhole</code></td>
<td align="center">○</td>
<td align="center">◆</td>
<td align="center">○</td>
<td align="center">◆</td>
<td align="center">○</td>
<td align="center">◆</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>device_forwarding_packet_corruption</code></td>
<td align="center">○</td>
<td align="center">◆</td>
<td align="center">○</td>
<td align="center">◆</td>
<td align="center">○✓</td>
<td align="center">◆</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>dns_port_blocked</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>host_static_blackhole</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
</tr>
<tr>
<td><code>http_acl_block</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>icmp_acl_block</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
</tr>
<tr>
<td><code>icmp_frag_needed_filter_misconfiguration</code></td>
<td align="center">◆</td>
<td align="center">◆✓</td>
<td align="center">◆</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆</td>
<td align="center">◆✓</td>
</tr>
<tr>
<td><code>mtu_mismatch</code></td>
<td align="center">◆</td>
<td align="center">◆✓</td>
<td align="center">◆</td>
<td align="center">◆✓</td>
<td align="center">◆✗</td>
<td align="center">◆✓</td>
<td align="center">◆</td>
<td align="center">◆✓</td>
</tr>
<tr>
<td><code>ospf_acl_block</code></td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆✗</td>
<td align="center">◆✓</td>
</tr>
<tr>
<td><code>vrf_dscp_remarking</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○✓</td>
<td align="center">◆✓</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>wireguard_allowed_ips_misconfiguration</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○✓</td>
<td align="center">◆✓</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>wireguard_peer_key_misconfiguration</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○✓</td>
<td align="center">◆✓</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>load_balancer_overload</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>nat_mapping_removed_without_drain</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○✓</td>
<td align="center">◆✓</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>snat_port_pool_exhaustion</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○✓</td>
<td align="center">◆✓</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>dhcp_missing_subnet</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>dhcp_service_down</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>dns_lookup_latency</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>dns_record_error</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>dns_service_down</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>host_incorrect_dns</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>host_incorrect_gateway</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>host_incorrect_ip</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>host_incorrect_netmask</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>host_ip_conflict</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>host_missing_ip</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>mac_address_conflict</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>receiver_resource_contention</code></td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>sender_resource_contention</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>tls_certificate_expired</code></td>
<td align="center">○</td>
<td align="center">○</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>overlay_qos_ef_undersized</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>tcp_receive_window_limited</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>arp_cache_poisoning</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>bgp_hijacking</code></td>
<td align="center"></td>
<td align="center"></td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✗</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
<td align="center">◆✓</td>
</tr>
<tr>
<td><code>dhcp_spoofed_dns</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>dhcp_spoofed_gateway</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>dhcp_spoofed_subnet</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
<tr>
<td><code>web_dos_attack</code></td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center">○✓</td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
<td align="center"></td>
</tr>
</tbody>
</table>

When you add, remove, or retarget cases (new failure, new scenario, or a `TAGS` / `COMPATIBLE_COLUMNS` / registry change that changes compatibility), refresh this section in the same change.

## Regeneration

Regenerate the candidate catalog:

```shell
nika benchmark generate
```

Then refresh the capability coverage tables:

```shell
uv run python scripts/render_coverage_matrix.py --write-docs
```

Candidate generation does not select tasks or create release splits. Benchmark releases ship under `benchmark/releases/`.

### Prepare Dev and Test splits

Before [freezing a release](../operations/cli-reference.md#nika-benchmark), use the same failure set in Dev and Test and keep task definitions disjoint. Multi-fault tasks contribute each individual failure to the failure-set comparison, except combination members, which exist only inside multi-fault tasks. A new split admits a multi-fault task only when it reproduces a [tested catalog task](../operations/failures.md#failure-combinations) and carries `slice: multi_fault`; an optional `combination` field must name that catalog combination. Network isolation depends on the environment:

| Environment | Required separation between Dev and Test |
| --- | --- |
| ISP environments | Different backbone graphs. Named protocol variants of the same graph still share its identity. |
| Fixed-size `k8s_lab` and `llmd_lab` clusters | Different faulted components, using resolved `root_causes` and canonical resource identity independently of fault type. This replaces network-variant isolation for these clusters; healthy cluster tasks are excluded from component comparison. |
| Other environments | Different deployment variants, even when faults differ. Variant identity includes environment, scale, routing options, backend, and router profile; omitted defaults are resolved before comparison. |

Published releases retain their original split rules. Passing the new candidate gate does not resample or modify an existing release.
