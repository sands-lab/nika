# MCP servers

Use this reference to find the tools available during an agent diagnosis session on the current benchmark engine. The MCP gateway exposes session-scoped HTTP endpoints; agents load their URLs with `DiagnosisAgent.diagnosis_mcp_config()` (see [Python MCP client](agent-reference.md#python-mcp-client)). Published releases pinned to earlier engines keep their pinned tool sets and response schemas.

The [server registry](../../src/nika/mcp/registry.py) selects diagnosis servers from the scenario name, tags, backend, and router platform. Every diagnosis session receives `kathara_base_mcp_server` and `packet_capture_mcp_server` (legacy published releases `0.1.0` and `0.2.0` also receive `pingmesh_mcp_server`). The base server works with Kathara and Containerlab despite its name. The gateway exposes `task_mcp_server` only after the agent advances to submission.

## Run commands on environment nodes

Use `exec_shell(host_name, command, timeout=10)` on nodes with the `host`, `server`, `service`, or `controller` role. Session access rules can further restrict which nodes an agent can reach. Set `timeout` in seconds when a command such as `kubectl` needs longer.

Use `device_read(host_name, commands)` to inspect FRR routers, plain Linux routers, Open vSwitch switches, BMv2 switches, and SONiC routers (for the commands listed below). For SONiC CLI commands and for SR Linux, IOS XR, and RouterOS devices, use the [dedicated diagnosis tools](#use-dedicated-diagnosis-tools).

| Task | Tool | Example |
| --- | --- | --- |
| Check a route on an FRR router (e.g., `dc_clos`) | `device_read` | `device_read(host_name="leaf_1", commands=["vtysh -c 'show ip route'"])` |
| Inspect interfaces on an FRR router (e.g., `dc_clos`) | `device_read` | `device_read(host_name="leaf_1", commands=["ip -s addr"])` |
| Read operational state (`operstate`) of a topology-declared data interface on a router or switch (e.g., `dc_clos`) | `device_interface_state` | `device_interface_state(host_name="leaf_1", interface="eth1")` |
| Read aggregate IPv4, ICMP, TCP, and UDP counters from `/proc/net/snmp` on an FRR router (unsupported on SONiC) | `device_protocol_counters` | `device_protocol_counters(host_name="leaf_1")` |
| Check an endpoint's local gateway (e.g., `routeros_simple_bgp` / `iosxr_simple_bgp`) | `exec_shell` | `exec_shell(host_name="pc1", command="ping -c 2 195.11.14.1")` |
| Inspect Kubernetes nodes from the controller (e.g., `k8s_lab`) | `exec_shell` | `exec_shell(host_name="controller", command="kubectl get nodes --no-headers")` |

| Platform | Accepted `device_read` commands |
| --- | --- |
| FRR routers | `vtysh` (including configuration commands) and the allowlisted Linux networking CLI programs in [`device_read.py`](../../src/nika/mcp/device_read.py) (flags that run external programs or read local files are rejected) |
| Plain Linux routers (for example, `dc_exit` in `k8s_lab`) | The allowlisted Linux networking CLI programs in [`device_read.py`](../../src/nika/mcp/device_read.py) (flags that run external programs or read local files are rejected; `vtysh` is accepted only on FRR and SONiC devices) |
| Open vSwitch switches | `ovs-ofctl`, `ovs-vsctl`, `tc qdisc show`, `tc -s qdisc show`, and `tc filter show` |
| BMv2 switches | `pgrep -a simple_switch`, `tc qdisc show`, `tc -s qdisc show`, and `tc filter show` (for port bindings, counters, and gateway state, see [P4 / BMv2](#p4--bmv2-kathara_bmv2_mcp_server)) |
| SONiC routers | `vtysh`, `iptables -S`, and `pgrep -a <pattern>` (use `sonic_exec_cli` for SONiC CLI commands, which rejects `iptables` and `pgrep`; arbitrary Linux shell commands on SONiC routers are unavailable because `exec_shell` rejects routers) |

Each entry in `commands` must be a single supported CLI invocation (no shell pipelines or operators). Send one to eight commands per `device_read` call. Each command has a ten-second timeout. If the combined output exceeds 64 KiB, `device_read` returns an error before the [gateway output limit](#tool-output-limit). Narrow the command or split the batch to recover. For large `conntrack -L` results, NIKA can reduce the output before applying the limit. A successful abbreviated result contains `REPLY_DST_PORTS` ranges and only the first connection rows. Releases pinned to earlier engines such as `0.2.0` expose `exec_shell` on routers instead of `device_read`.

For a `device_read` timeout, the MCP response has `isError: true` and `[TIMEOUT] Device command exceeded its ten-second timeout` in the text content. For `exec_shell`, look for `[TIMEOUT] Command '<command>' on '<node>' exceeded <seconds>s.` in the response text, even if the MCP response has `isError: false`.

See [Trace event contract](agent-reference.md#trace-event-contract) for how NIKA counts tool errors.

The base server also exposes `curl_web_test` for repeated HTTP timing measurements. It sends `Accept-Encoding`, and each line ends with `http_code` and `size_download`. Use `iperf_test` for a two-node throughput test.

Use `active_tcp_probe` to send deterministic TCP payloads over a chosen five-tuple between endpoints with `python3` installed. Pick an unused `destination_port` for the probe's listener. This example uses endpoints from `p4_dc_gateway`.

```python
active_tcp_probe(
    source="client_1",
    destination="service_1_1",
    source_port=40000,
    destination_port=18080,
    payload_seed=1,
)
```

Ports (`source_port`, `destination_port`) must be in `1–65535`. Optional arguments: `packets` (`>= 1`, default `32`), `payload_size` (`>= 33` bytes, default `256`), and `destination_address` (another IPv4 or IPv6 address owned by `destination`, such as its loopback; defaults to its data-plane address).

Check the MCP `isError` flag first. If it is true, read the error message in `content`. Otherwise, read `destination_address` and `status` in the structured probe result.

| `status` | Meaning |
| --- | --- |
| `ok` | Listener acknowledged all requested probe payloads (`result.acked == packets`, with `result.elapsed_ms`). |
| `failed` | Socket/connection error (`result.error`), fewer listener payload acknowledgments than requested (`result.acked < packets` with `result.elapsed_ms` and no `error`), or malformed probe output (top-level `error`). |
| `unavailable` | Probe could not start or confirm the listener on `destination_port` (for example, the port is already in use or the listener returned malformed output). |
| `unsupported` | `python3` is missing on `source` or `destination`. |

## Use dedicated diagnosis tools

| Server | When selected | Tools and purpose |
| --- | --- | --- |
| `pingmesh_mcp_server` | Legacy published releases (`0.1.0`, `0.2.0`) | `run_pingmesh_snapshot` probes endpoint pairs and returns the summary and anomalies first. Pairs are sampled evenly across sources, and the summary reports `candidate_pairs` and whether the probe was capped, by `max_pairs` or, at a high `count`, by the snapshot's time budget. Pairs a scenario isolates by design are probed separately and are anomalies (`policy_violation`) only when reachable. The latency threshold never drops below the scenario's design RTT. Healthy per-pair rows appear only with `include_healthy=true`. A pair that times out or fails is reported as that pair's `unknown` anomaly; the rest of the snapshot still returns. |
| `packet_capture_mcp_server` | Every diagnosis | `packet_capture_start`, `packet_capture_stop`, and `packet_capture_inspect` collect bounded packet evidence on a node. |
| `kathara_frr_mcp_server` | Kathara scenarios tagged `rpki` | `frr_get_rpki_status` gathers RTR cache state and optional prefix validation evidence. |
| `kathara_iosxr_mcp_server` | Kathara IOS-XR scenarios | `iosxr_exec` runs commands through the XR CLI path. |
| `kathara_routeros_mcp_server` | Kathara RouterOS scenarios | `routeros_exec` reaches RouterOS through its internal management hop. |
| `containerlab_srl_mcp_server` | Containerlab routing scenarios on SR Linux | `srl_exec_cli` runs commands through SR Linux CLI. |
| `containerlab_sonic_mcp_server` | Containerlab routing scenarios on SONiC (`device_profile: sonic`) | `sonic_exec_cli` runs one SONiC CLI command: `show`, `config`, `vtysh`, `redis-cli`, `sonic-db-cli`, `ping`, or `traceroute`. Pass CLI arguments directly. Shell operators such as pipes are rejected. |
| `kathara_bmv2_mcp_server` | Kathara P4 scenarios | `p4rt_exec` runs read-only P4Runtime queries through `fabric_mgr`, `bmv2_get_ports` inspects switch port bindings, carrier, MTU, and counters, and on `p4_dc_gateway` `lb_get_state` reads gateway L4 load-balancer connection counts, configuration, and recent pool events. |
| `kathara_sdn_mcp_server` | Kathara SDN scenarios | `sdn_onos_rest` queries ONOS REST through `fabric_mgr`. |
| `kathara_telemetry_mcp_server` | Kathara telemetry scenarios | `int_query_telemetry` filters observed INT-MX packet and hop records. |
| `kathara_netflow_mcp_server` | Sessions started with `telemetry: [netflow]` | `flow_records` reads flow records and `flow_top_talkers` ranks aggregated flow groups from `telemetry_collector` (IPFIX, NetFlow, or sFlow), alongside `flow_coverage`, `flow_conversations`, `flow_timeline`, `flow_current_load`, and read-only `nfdump`. |
| `kathara_prometheus_mcp_server` | Sessions with `prometheus` telemetry. On the current engine, `netflow` or `pingmesh` also selects this server. | `prometheus_query` runs PromQL on `telemetry_collector`. Enable `prometheus` for device metrics, `netflow` for flow metrics, and `pingmesh` for endpoint probe metrics. |
| `kathara_syslog_mcp_server` | Sessions started with `telemetry: [syslog]` | `syslog_query` reads device syslog stored by `telemetry_collector`. |
| `k8s_mcp_server` | Kubernetes scenarios when `nika.k8s.access` permits MCP | `k8s_list_events` queries session-scoped Kubernetes events. |

### SDN (`kathara_sdn_mcp_server`)

Call `sdn_onos_rest` with paths such as `/onos/v1/devices`, `/onos/v1/flows`, or `/onos/v1/statistics/ports`. Use `device_read` for `ovs-ofctl` or `ovs-vsctl` on a switch and `exec_shell` for controller logs on `onos`. Enable [NetFlow and Prometheus telemetry](../operations/network-scenarios.md#telemetry) when the agent should query stored flow records and OpenFlow port time series.

### P4 / BMv2 (`kathara_bmv2_mcp_server`)

Call `p4rt_exec` with read-only subcommands such as `read`, `read --switch leaf_1`, `read-table --switch leaf_1 --table ipv4_lpm`, `counters`, or `probe --switch leaf_1`; run `--help` for the full list of accepted commands. The tool rejects every other subcommand and option, so an agent cannot change switch state through it. Use `bmv2_get_ports(switch, interface=...)` to inspect switch port bindings, carrier, MTU, and counters. On `p4_dc_gateway`, use `lb_get_state(gateway, limit=..., offset=...)` on a load-balancing gateway (it rejects ordinary fabric switches) to read connection counts, load-balancer configuration, and recent pool events. Use `exec_shell` on the controller to read its write log in `/var/log/p4rt/controller.log`. Enable [Prometheus telemetry](../operations/network-scenarios.md#telemetry) when the agent should query pipeline-counter time series. On `p4_dc_gateway`, `int_query_telemetry` returns observed INT-MX traces.

### Telemetry (`kathara_telemetry_mcp_server`)

Call `int_query_telemetry` with a `start_time` (for example `"-600"` for the last ten minutes) and optional `end_time` to inspect INT-MX traces. The engine pinned by release `0.2.0` returns a flat list of traces and accepts time bounds, flow and packet filters, and `limit`. The `view`, `summary`, `offset`, `egress_switch`, `egress_port`, and `downstream_switch` arguments require the current engine.

The current trace and delivery views hold back incomplete traces during a 2-second in-flight grace period. Choose a query mode for the evidence you need.

- **Inspect traces (`view="traces"`, default)**: returns `records`, `offset`, and `next_offset` within the tool output budget (default `limit=20`). Accepts flow, packet, and egress filters (`egress_switch`, `egress_port`); ignores `downstream_switch`.
- **Count delivery (`view="delivery"`)**: returns per-page `observed`, `delivered`, and `missing` counts (up to `limit` mature traces) plus `offset` and `next_offset`. Accepts flow, packet, and egress filters; optionally set `downstream_switch` to change the delivery target without changing selected traces or `observed`.
- **Compare port summaries (`summary=true`)**: returns one page of matching ten-second per-port buckets (default `limit=20`) within a 15-minute retention window, reporting received hop count, hops carrying an ECN Congestion Experienced (CE) mark, new CE marks applied at that port, queue depth in packets, and latency in nanoseconds (including an approximate p95 upper bound). Summary mode rejects `view="delivery"`, `downstream_switch`, `egress_switch`, `egress_port`, and all flow and packet filters (`src`, `dst`, `protocol`, `src_port`, `dst_port`, `flow_id`, `packet_id`).

#### Delivery response fields (`view="delivery"`)

| Field | Meaning |
| --- | --- |
| `observed` | Matching traces counted on this page. |
| `delivered` | Traces observed at the sink by default. With `downstream_switch`, a trace counts when `arrival_switches` contains that switch or `hop_sequence` contains a hop at that switch. A matching hop can appear anywhere in the sequence. |
| `missing` | Matching traces not observed at the delivery target. |
| `max_queue_occupancy` | Maximum modeled egress queue depth in packets across matching hops on this page (not the real kernel or BMv2 queue; see [`p4_dc_gateway`](../operations/network-scenarios.md#p4_dc_gateway)), or `null` when no hops match. |
| `destinations` | Included when `egress_switch` is set and `egress_port` is omitted. Each row groups observations by `egress_port` and `dst`. `destinations[].delivered` counts matching egress hops on traces seen at the sink, even when `downstream_switch` is set. A trace that crosses the same port twice can add two to that port's count. Page-level `delivered` counts each trace once. `destinations[].lost` counts traces with no sink observation whose last observed hop was on `egress_switch`. |
| `offset`, `next_offset` | Pagination cursor for the current filtered result set. |

#### Pagination, retention, and truncation recovery

- **Fixed windows**. Use absolute `start_time` and `end_time` from the collector's clock. Reuse those bounds and the same filters on each request and advance with `next_offset`.
- **Trace and delivery pages**. The collector compacts its trace log when it exceeds 32 MiB, keeping up to the last 16 MiB. A query scans at most the latest 100,000 records still in that log. Combine page totals only for a settled window covered by both limits. Late hop updates can change recent results, and new records can shift the available window between pages.
- **Summary pages**. `summary=true` returns the whole ten-second buckets that overlap the window. Choose a window within the retained 15 minutes and wait for the collector to flush its last bucket before paging. See the [collector implementation](../../src/nika/net_env/p4_dc_gateway/collector.py) for retention and flush behavior.
- **Truncation**: trace and summary pages fit the tool output budget (an individual oversized trace returns an explicit error). If a delivery page is truncated by the gateway output limit, restart at `offset=0` with the same fixed window: lower `limit` to keep counting the same population, or narrow the egress filter to count a smaller subset.

### NetFlow (`kathara_netflow_mcp_server`)

Call `flow_records` on the current engine to read individual flow records (default `start_time="-600"` for the last ten minutes, `order_by="tstart"`, `limit=25`), passing optional `exporter` (a device name) and an nfdump `filter` such as `proto udp and dst ip 10.254.0.6`. (The older `0.2.0` engine implemented `netflow_query` instead, though published release `0.2.0` enables no NetFlow tasks and omits the NetFlow server from its manifest.)

To sum and rank traffic by group, call `flow_top_talkers`:

| Argument | Purpose |
| --- | --- |
| `aggregate_by` | Required list with at least one grouping key: `router`, `inif`, `outif`, `proto`, `srcip`, `dstip`, `srcport`, `dstport`, `tos`, `nexthop`, `srcas`, `dstas`, or subnet keys such as `srcip4/24`. `flow_top_talkers` always includes `router`, so totals stay per exporter even when you pass only a key such as `srcip`. |
| `start_time`, `end_time` | Query time window (default `start_time="-600"`). |
| `exporter`, `filter` | Optional device name and nfdump filter expression. |
| `order_by` | Ranking metric: `bytes` (default), `packets`, `flows`, `pps`, `bps`, `bpp`, `tstart`, `tend`, or `duration`. |
| `limit` | Maximum rows returned (default `25`). |

Use `flow_coverage` to check which exporters reported traffic, `flow_conversations` (requires `exporter`) for bidirectional pair totals on that device, `flow_timeline` for time-bucketed rates, `flow_current_load` for recent load per exporter, and read-only `nfdump` for custom filters or output formats.

Flow records are per-exporter observations: each device exports only the traffic it receives, and sampled exporters (such as SR Linux sFlow) can miss short flows, so the absence of a record does not prove traffic missed a device. When the healthy exporter inventory has a mapping, `flow_records` already returns `in_if_name` and `link_peers` alongside the numeric `in_if`. The server is selected when a session enables `netflow` [telemetry](../operations/network-scenarios.md#telemetry).

If `in_if_name` is unavailable, map the numeric `in_if` by exporter platform:

| Platform | Meaning of `in_if` | Manual lookup |
| --- | --- | --- |
| FRR | Kernel ifindex | `device_read` with `ip -o link` |
| OVS (`sdn_l3_clos`) | OpenFlow port | `device_read` with `ovs-ofctl -O OpenFlow13 dump-ports-desc <bridge>` |
| Containerlab SR Linux | sFlow ifIndex | Inspect the exporter's sFlow interface index mapping |
| Containerlab SONiC | Kernel ifindex of `Ethernet<N>` | Operator-only: `ip -o link` inside the container (agents can check port names and state separately with `sonic_exec_cli` `show interfaces status` or `device_interface_state`, which do not report kernel ifindex) |
| Kathara RouterOS | Traffic-flow interface index | Inspect the RouterOS interface index mapping |

### Prometheus (`kathara_prometheus_mcp_server`)

Use an instant query to see whether scrape targets answer.

```python
prometheus_query(query="up")
```

For a range query, pass `start_time`, such as `"-600"` for the last ten minutes. `end_time` defaults to now. Set `step` for the range resolution and `limit` to cap the number of returned series.

| Series | Labels | Scrape interval |
| --- | --- | --- |
| Kathará device metrics | `node` identifies the exporting device. Interface series use `device` for the interface name. BGP series use `neighbor` for the peer. | 5 seconds by default. The RouterOS job uses 15 seconds. |
| Containerlab SR Linux and SONiC device metrics | `node`, `device`, and `neighbor` have the same meanings. | 15 seconds. |
| PingMesh endpoint probes (`probe_success`, `probe_duration_seconds`) | `source`, `target`, `module` (`icmp`, `tcp_connect`, `http`, or `dns`), and `expected` (`reachable` or `isolated`). | 15 seconds. |

| Query | What it shows |
| --- | --- |
| `node_network_up == 0` | Linux interfaces that are down |
| `rate(node_network_receive_bytes_total{node="chinng"}[30s])` | Receive rate on one Linux node |
| `frr_bgp_peer_up{node="leaf_1"}` | FRR BGP session |
| `openflow_port_rx_bytes{node="leaf_1"}` | OVS port counters |
| `p4_ingress_packets{node="spine_1"}` | BMv2 pipeline counters |
| `srl_interface_in_packets{node="leaf1"}` | SR Linux interface packets |
| `srl_bgp_peer_up{node="leaf1"}` | SR Linux BGP session |
| `sonic_interface_in_packets{node="leaf1"}` | SONiC port packets |
| `xr_interface_in_packets{node="router1"}` | XRd interface packets |
| `xr_bgp_peer_up{node="router1"}` | XRd BGP session |
| `routeros_interface_rx_packets{node="router1"}` | RouterOS interface packets |
| `probe_success{expected="reachable"} == 0` | Failed PingMesh endpoint probes (`pingmesh` telemetry on the current engine; check `expected="isolated"` `== 1` for isolation violations) |

PingMesh rotates targets when they exceed its per-scrape budget. If `pingmesh_coverage_window_seconds` is zero, check `pingmesh_candidate_targets` for an empty target set and `pingmesh_probe_budget_per_second` for a zero budget. Check that `probe_success` has samples for the relevant `source`, `target`, and `module` during your query window. A value of `1` confirms reachability for `expected="reachable"` and indicates an isolation violation for `expected="isolated"`.

Linux nodes export the network stack: `node_network_*`, `node_netstat_*`, `node_sockstat_*`, `node_nf_conntrack_*`, and `node_arp_*`. FRR also exports `frr_bgp_peer_up` and `frr_bgp_peer_prefixes`. OVS exports `openflow_port_*`. P4 fabrics export `p4_ingress_*` and `p4_egress_*`, and on the gateway pipeline SYN and non-SYN flow totals. SR Linux exports `srl_interface_*` and `srl_bgp_peer_up`. SONiC exports `sonic_interface_*` port counters from COUNTERS_DB, which `show interfaces counters` also reads, plus `frr_bgp_peer_up` and `frr_bgp_peer_prefixes`. XRd exports `xr_interface_*` and `xr_bgp_peer_*`. RouterOS exports `routeros_interface_*` and `routeros_bgp_peer_up`.

### Syslog (`kathara_syslog_mcp_server`)

Call `syslog_query` with a time window, for example `start_time="-600"` for the last ten minutes. Pass `host` for one device, `program` for a syslog tag such as `bgpd`, and `contains` for a message substring. Rows are `{time, host, program, message}`. Linux and OVS devices forward `/dev/log` over the management VRF after FRR `log syslog`. SR Linux sends syslog over UDP 514 from the mgmt network-instance on the lab management network. SONiC's rsyslogd forwards over the lab management network. XRd uses that Linux forwarder because extra Kathara NICs stay on Linux. RouterOS uses a remote logging action. The server is selected when a session enables `syslog` [telemetry](../operations/network-scenarios.md#telemetry).

### Kubernetes (`k8s_mcp_server`)

Call `k8s_list_events(namespace=..., limit=...)` for event evidence. It returns one JSON object per event. Use `exec_shell` on `controller` for other Kubernetes operations, such as `kubectl get nodes --no-headers`, `kubectl describe pod ...`, or `kubectl logs ... --tail=20`. Set a longer timeout for slow API calls. The server is selected when `nika.k8s.access` is `auto` or `mcp`; `kubectl_only` omits it.

## Capture packets

Capture needs `dumpcap` or `tcpdump` on the node. Inspection uses the node's `tshark` when available; otherwise NIKA runs it in a temporary container using its base image. No host `tshark` installation is needed. Capture files and metadata stay on the node.

1. Call `packet_capture_start(device, interface, capture_filter=..., max_duration_sec=..., max_packets=...)`. It returns a `capture_id`.
2. Run traffic with `exec_shell`, `active_tcp_probe`, or the scenario's traffic workflow.
3. Call `packet_capture_stop(capture_id)`.
4. Call `packet_capture_inspect(capture_id, view="summary", limit=...)` or use the `packets`, `protocol`, or `expert` view. Pass a Wireshark display filter when needed.

Set bounded duration and packet limits. The capture and metadata remain on the node; the stop result includes the container path.

A valid capture with zero packets still returns an artifact. If no nonempty capture file exists, stopping fails and marks the capture as failed; start a new capture rather than inspecting the failed one.

`interface` must exist on the node; otherwise `packet_capture_start` fails and lists the node's interfaces. On SR Linux nodes, `ethernet-1/N`, `ethernet-1/N.0`, `e1-N`, and the plan name `eth{N-1}` all capture on data port `e1-N`, which carries both transit and control-plane traffic. On SONiC nodes, port `EthernetN` captures on the container data interface `eth{N/4+1}` that carries it, the same interface the topology names.

## Tool output limit

Long command output, routing tables, and device logs can fill the agent's context window. The MCP gateway caps retained tool text at 10,000 characters per result. Truncation warnings and elision markers can add characters beyond that budget, and the gateway preserves non-text content.

The limit is part of what the agent observes, like the tool list and the phase rules, so every agent gets the same one and each release's [benchmark engine](../development/benchmark-contracts.md#c-agent-interface) fixes it. A larger or disabled limit would change the task and make scores incomparable, so NIKA has no setting for it.

The limit is a ceiling, not context management. To read less, an agent asks for less: `prometheus_query`, `syslog_query`, `flow_records`, `flow_top_talkers`, and `k8s_list_events` take a `limit`; `packet_capture_start` takes a capture filter, `max_packets`, and `max_duration_sec`, and `packet_capture_inspect` takes a display filter and a `limit`; and `exec_shell` commands can pipe through `head` or `grep`. Deciding what stays in the model's context across calls is the harness's job, because only the harness knows its model's context window.

Results truncated by the gateway begin with a warning. Flow queries can also hit their own output cap and return `truncated: true` without a gateway warning. With `truncated: false`, `flow_records` and `flow_top_talkers` can still return only the first rows up to `limit`.

| Truncated response | How to continue |
| --- | --- |
| A paginated `rows` response reports `omitted_rows` and advances `next_offset`. | Request the next page with `next_offset`. |
| A paginated response has `"rows": []` and `next_offset` stays at the current offset. | Narrow the query or choose a tool that returns less detail. The first row could not fit alongside the response metadata. |
| The response has no pagination, as with `flow_records`, `flow_top_talkers`, lists, or plain text. | Use a smaller `limit` where supported, narrow the filter, or tighten the capture or time bounds. |

MCP clients should read `omitted_rows` and `next_offset` from the bounded JSON or text block after the truncation warning. The gateway removes `structuredContent` on truncated responses. See [`tool_output.py`](../../src/nika/mcp/tool_output.py).

## Submit a diagnosis

`task_mcp_server` exposes `submit` after `begin_submission_mcp_phase(session_id, diagnosis_report)`. Read `resource_id` and `fault_type` values from the frozen submission context, then call `submit` with `is_anomaly` and `root_causes: [{resource_id, fault_type}, ...]`. The server accepts only catalog IDs. See [Root-cause ground truth and scoring](../benchmarks/root-cause-evaluation.md).
