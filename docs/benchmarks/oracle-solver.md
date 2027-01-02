# Oracle solver

Use the `oracle` agent to check whether a failure is observable through the same [MCP tools](../agents/mcp-servers.md) that other agents receive. The oracle knows the injection parameters and follows a playbook for each failure. It must observe the required evidence before it submits the root cause.

Use its report to find missing evidence, inaccessible tools or incorrect labels. Exclude oracle scores from agent comparisons.

## Run the oracle on a benchmark release

Run the following command on a host prepared by the [installation guide](../operations/installation.md). The oracle needs neither model credentials nor an agent sandbox. For release `0.2.0` and later pinned releases that include an oracle, the release’s [benchmark engine](benchmark-configuration.md#release-runs-and-retries) runs its own oracle, playbooks, MCP tools and scorer inside Docker.

```shell
uv run nika benchmark run --release 0.3.0 --split test --agent oracle
```

To run one trial, append `--task-id {task_id}__t01`. For a session where you injected the failure yourself, use `uv run nika agent run --agent oracle`. That session uses your installed playbooks. To check a healthy network this way, start the environment with [PingMesh telemetry](../operations/network-scenarios.md#telemetry), because the oracle reads the recorded probes.

[Release 0.1.0](../compat/release-0.1.0.md) does not include an oracle solver, so `--agent oracle` fails during preflight on `0.1.0`; evaluate `0.1.0` with a sandboxed diagnosis agent or `mock` instead. For remote or Firecracker execution, use a sandboxed agent.

Each trial directory also contains `oracle.json`. `solved` is true when the oracle confirmed every injected failure. Each entry in `faults` lists its steps (tool call, expected observation, whether it held, and an output excerpt) and `failed_evidence`, the numbers of the evidence steps that did not hold. A readable version of the same steps is the diagnosis report, which `nika inspect` shows.

## Read a task's reference diagnosis

Use `nika benchmark describe --oracle` to inspect the reference diagnosis without deploying the network. A pinned release uses its engine for the preview, so Docker must be available. The legacy release `0.2.0` preview below starts with `run_pingmesh_snapshot`; release `0.3.0` and the installed engine query `probe_success` through `prometheus_query` when the session records PingMesh telemetry.

```shell
uv run nika benchmark describe enterprise_branch__link_down__hcecf68b8564f \
  --release 0.2.0 --split test --oracle
```

```yaml
oracle:
- fault_type: link_down
  finding: The link on br1_corp_pc:eth0 has no carrier, so every path across it is cut.
  steps:
  - step: 1
    purpose: 'Triage: measure reachability and latency across the endpoint mesh.'
    call:
      tool: run_pingmesh_snapshot
      args: {}
  - step: 2
    purpose: List interface states and routes on br1_corp_pc, an endpoint of the unreachable paths.
    call:
      tool: exec_shell
      args:
        host_name: br1_corp_pc
        command: ip -br link; ip route
        timeout: 15
  - step: 3
    purpose: Check the operational state of br1_corp_pc:eth0.
    call:
      tool: exec_shell
      args:
        host_name: br1_corp_pc
        command: ip -d link show dev eth0; ip -br addr show dev eth0
        timeout: 15
    expect: br1_corp_pc:eth0 is operationally down
    evidence: true
  submit:
  - resource_id: link/br1_corp_pc2:eth0--br1_corp_pc3:eth0--br1_corp_pc4:eth0--br1_corp_pc:eth0--br1_edge:eth0
    fault_type: link_down
```

Playbooks that read the running environment's state, such as those for Containerlab tasks, cannot be built offline; for them `describe --oracle` prints `unavailable offline`, so run the oracle on a live session instead.

---

## How the oracle solves a task

1. It rebuilds each injected failure from the session's injection record and asks the failure for its playbook.
2. Release `0.3.0` and the installed engine start a failure investigation by querying `probe_success` through `prometheus_query` when the session records PingMesh telemetry; legacy release `0.2.0` starts with a PingMesh snapshot (`run_pingmesh_snapshot`). The oracle then runs the playbook in order, retrying individual checks up to the number of attempts the playbook sets.
3. It submits the ground-truth root causes of every failure whose evidence steps all hold. In a multi-fault task it can therefore submit the confirmed faults and leave out an unconfirmed one, which earns partial RCA credit while `oracle.json` reports `solved: false`. When no failure is confirmed, it does not submit, so the trial ends as `no_submission` and scores 0.

For a custom `healthy` task, set `telemetry: [pingmesh]` in the case YAML. Release `0.3.0` and the installed engine use `prometheus_query` to check recorded reachability and isolation. The oracle submits `is_anomaly: false` only when the probes confirm the policy. Without probe data, the trial ends with `no_submission`. Legacy release `0.2.0` uses a PingMesh snapshot instead.

## Write a playbook for a new failure

Implement `oracle_playbook(params)` on the failure class. Choose a [step builder](../../src/nika/failures/support/oracle.py) for each observation. Use `router_cli` for a routing command, `interface_read` for interface details and `carrier_read` for operational link state. These builders choose the tool from the target node's capabilities.

For example, [LinkFailure](../../src/nika/failures/link_interface/link.py) checks carrier on the affected attachment. The local observation is required evidence. When a peer is available, the playbook also reads its carrier for context.

```python
from nika.failures.support.oracle import carrier_read

step = carrier_read(
    self.net_env,
    host,
    intf,
    up=False,
    purpose=f"Check carrier on {host}:{intf}.",
)
```

Use the following checks to verify the evidence behind the diagnosis.

- Collect evidence only through the agent's MCP tools. Injection parameters and the topology may choose where to look, but not what is observed.
- Mark as evidence only the observations that tell this failure apart from similar ones in the [fault ontology](root-cause-evaluation.md#submit-a-diagnosis). For example, `dns_service_down` needs no `named` process and no port 53 listener, while `dns_port_blocked` needs `named` running behind a port 53 drop rule.
- Keep steps read-only. Probe traffic is fine; configuration changes and restarts are not.
- Cover each supported backend and device profile. Test your changes on a live session with `uv run nika agent run --agent oracle` after injecting the failure, or use `uv run nika benchmark run --config benchmark/working/cases.yaml --agent oracle --task-id {task_id}`. A published release runs the playbooks in its own image.

## Release 0.2.0 results

On 2026-10-31, with one trial per task, the oracle solved 166 of the 169 tasks in release 0.2.0 with detection and RCA scores of 1.0. Rerunning the other three solved them too: `k8s_lab__bgp_asn_misconfig__he4a55dc53b83` after a playbook fix, and the two `receiver_resource_contention` tasks (`llmd_lab__receiver_resource__h494b49e3caef` and `dc_clos__receiver_resource_c__ha2be5b357067`) after a correction to the injected fault. In release 0.2.0 that fault limits the receiver to 0.02 CPU, so any command run on the receiver can take more than a minute. The correction raises the limit to 0.05 CPU, which still roughly halves the download rate. Because it changes the injected fault, the correction belongs to the next benchmark revision under the [versioning policy](../../VERSIONING.md).
