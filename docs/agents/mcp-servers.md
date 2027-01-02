# MCP servers

Use this reference to choose tools for the current network and stay within the [configured tool call limits](agent-reference.md#run-settings).

To inspect a router during diagnosis, load the session's MCP connections with `self.diagnosis_mcp_config()` and list their tools. Use the [Python MCP client](agent-reference.md#python-mcp-client) to call `exec_shell` on `kathara_base_mcp_server`. Choose a node name from the current environment.

## Run commands on environment nodes

Use `exec_shell(host_name, command, timeout=10)` for ordinary commands. Set `timeout` in seconds when a command such as `kubectl` needs longer. Command output is subject to the [tool output limit](#tool-output-limit), so request bounded output with options such as `--no-headers`, `--tail`, or `-o jsonpath`. Commands run inside the named node and remain subject to the session's node access policy.

| Task | Node | Command |
| --- | --- | --- |
| Check a route | `router1` | `ip route` or `vtysh -c 'show ip route'` |
| Probe a destination | `pc1` | `ping -c 2 195.11.14.1` |
| Inspect interfaces | `router1` | `ip -s addr` |
| Read a file | `router1` | `cat /etc/frr/frr.conf` |
| Inspect Kubernetes nodes | `controller` | `kubectl get nodes --no-headers` |
| Inspect Kubernetes Pods | `controller` | `kubectl get pods -A --no-headers` |

`exec_shell` is the main tool for targeted checks. On IOS XR and RouterOS routers, use `iosxr_exec` or `routeros_exec` instead: the host tools `exec_shell`, `curl_web_test`, `iperf_test` and `active_tcp_probe` are refused there, and the router tools run router commands only. The base server also exposes `curl_web_test` for repeated HTTP timing measurements (a normal client: it sends `Accept-Encoding`, and each line ends with `http_code` and `size_download`), `iperf_test` for a two-node throughput test, and `active_tcp_probe` for deterministic TCP traffic over a selected five-tuple. These tools pass the URL and the `iperf_test` arguments to the program as arguments, so shell operators in them do not start other commands.

`active_tcp_probe` takes node names for `source` and `destination` and runs the listener on `destination`. `source_port`, `destination_port` and `payload_seed` are required and fix the five-tuple and payload; change the nodes or ports to exercise a different ECMP path. By default the source node connects to the destination node's data-plane address; set `destination_address` to another IPv4 or IPv6 address the destination node owns, such as its loopback. Both nodes need `python3`. Missing dependencies return `status: unsupported`; connection failures return `status: failed` with an error, and a probe with missing acks returns `status: failed`. Each probe result reports the `destination_address` it targeted; successful probes also return `acked` and `elapsed_ms` in `result`.

## Use dedicated diagnosis tools

Read the gateway’s advertised tools at the start of diagnosis. For a benchmark release, its engine supplies the catalog. Releases `0.1.0` and `0.2.0` expose on-demand PingMesh snapshots. The [current engine](../../src/nika/mcp/registry.py) selects servers from the environment, backend, device profile and telemetry settings. With [PingMesh telemetry](../operations/network-scenarios.md#telemetry), use [`prometheus_query`](#prometheus-kathara_prometheus_mcp_server) to read continuous measurements.

Every diagnosis includes `kathara_base_mcp_server` on both Kathará and Containerlab. All engines except `0.1.0` also provide `packet_capture_mcp_server`. The gateway exposes `task_mcp_server` only after NIKA freezes the diagnosis report.

| Server | When selected | Tools and purpose |
| --- | --- | --- |
| `pingmesh_mcp_server` | Published releases `0.1.0` and `0.2.0` | `run_pingmesh_snapshot` probes endpoint pairs and returns the summary and anomalies first. Pairs are sampled evenly across sources, and the summary reports `candidate_pairs` and whether the probe was capped, by `max_pairs` or, at a high `count`, by the snapshot's time budget. Pairs a scenario isolates by design are probed separately and are anomalies (`policy_violation`) only when reachable. The latency threshold never drops below the scenario's design RTT. Healthy per-pair rows appear only with `include_healthy=true`. A pair that times out or fails is reported as that pair's `unknown` anomaly; the rest of the snapshot still returns. |
| `packet_capture_mcp_server` | Every diagnosis except release `0.1.0` | `packet_capture_start`, `packet_capture_stop`, and `packet_capture_inspect` collect bounded packet evidence on a node. |
| `kathara_frr_mcp_server` | Kathara scenarios tagged `rpki` | `frr_get_rpki_status` gathers RTR cache state and optional prefix validation evidence. |
| `kathara_iosxr_mcp_server` | Kathara IOS XR scenarios | `iosxr_exec` runs commands through the XR CLI path. |
| `kathara_routeros_mcp_server` | Kathara RouterOS scenarios | `routeros_exec` reaches RouterOS through its internal management hop. |
| `containerlab_srl_mcp_server` | Containerlab routing scenarios on SR Linux | `srl_exec_cli` runs commands through SR Linux CLI. |
| `containerlab_sonic_mcp_server` | Containerlab routing scenarios on SONiC (`device_profile: sonic`) | `sonic_exec_cli` runs one SONiC CLI command: `show`, `config`, `vtysh`, `redis-cli`, or `sonic-db-cli`. It rejects shell operators such as pipes; use `exec_shell` for those. |
| `kathara_bmv2_mcp_server` | Kathara P4 scenarios | `p4rt_exec` runs read-only P4Runtime queries through the fabric controller `fabric_mgr`. |
| `kathara_sdn_mcp_server` | Kathara SDN scenarios | `sdn_onos_rest` queries ONOS REST through `fabric_mgr`. |
| `kathara_telemetry_mcp_server` | [`p4_dc_gateway`](../operations/scenarios/programmable-sdn-p4.md#p4_dc_gateway) | [`int_query_telemetry`](#telemetry-kathara_telemetry_mcp_server) queries [INT-MD](../../GLOSSARY.md#int-md) packet traces, with per-port summaries and path counts, in release `0.3.0` and working tasks. Release `0.2.0` runs [INT-MX](../../GLOSSARY.md#int-mx) and returns raw traces only; see [Release `0.2.0` queries](#release-020-queries). |
| `kathara_netflow_mcp_server` | Sessions started with `telemetry: [netflow]` | From release `0.3.0` onward and on the current engine, [flow tools](#netflow-kathara_netflow_mcp_server) such as `flow_records` and `flow_top_talkers` read and aggregate flow records stored by `telemetry_collector` (IPFIX, NetFlow, or sFlow). Published releases `0.1.0`, `0.2.0`, and `0.3.0` contain no NetFlow tasks. |
| `kathara_prometheus_mcp_server` | Sessions started with `telemetry: [prometheus]`; from release `0.3.0` onward and on the current engine, also `netflow` or `pingmesh` | `prometheus_query` runs PromQL against the metrics Prometheus stores on `telemetry_collector`. |
| `kathara_syslog_mcp_server` | Sessions started with `telemetry: [syslog]` | `syslog_query` reads device syslog stored by `telemetry_collector`. |
| `k8s_mcp_server` | Kubernetes scenarios when `nika.k8s.access` permits MCP | `k8s_list_events` queries session-scoped Kubernetes events. |

Both release engines cap concurrent PingMesh probes. Check `candidate_pairs` and the reported cap before drawing conclusions about pairs outside the sample.

### SDN (`kathara_sdn_mcp_server`)

Call `sdn_onos_rest` with paths such as `/onos/v1/devices`, `/onos/v1/flows`, or `/onos/v1/statistics/ports`, and pass `device` (such as `of:0000000000000001`) to keep only that device's items. Use `exec_shell` on a switch for `ovs-ofctl` or `ovs-vsctl`, and on `onos` to inspect controller logs. Enable [NetFlow and Prometheus telemetry](../operations/network-scenarios.md#telemetry) when the agent should query stored flow records and OpenFlow port time series.

### P4 / BMv2 (`kathara_bmv2_mcp_server`)

Call `p4rt_exec` with `read`, `read --switch leaf_1`, `read-table --switch leaf_1 --table ipv4_lpm`, or `counters`; `--help` lists these commands. The tool rejects every other subcommand and option, so an agent cannot change switch state through it. Use `exec_shell` for ordinary switch and controller commands, such as reading the controller's write log in `/var/log/p4rt/controller.log`. Enable [Prometheus telemetry](../operations/network-scenarios.md#telemetry) when the agent should query pipeline-counter time series. On `p4_dc_gateway`, use [`int_query_telemetry`](#telemetry-kathara_telemetry_mcp_server) to inspect observed packet traces.

### Telemetry (`kathara_telemetry_mcp_server`)

Use `int_query_telemetry` on [`p4_dc_gateway`](../operations/scenarios/programmable-sdn-p4.md#p4_dc_gateway) to inspect packet traces and compare congestion by port. With [In-band Network Telemetry in embedded-data mode (INT-MD)](../../GLOSSARY.md#int-md), each switch on a packet's path adds its hop metadata to the packet, and the leaf switch removes the metadata and reports what the packet collected as one packet trace; a switch can [leave out its hop](#int-eligibility). With `prometheus` telemetry, the collector also exports per-port and per-leaf [INT metrics](#int-metrics) to Prometheus.

The examples and reference below apply to release `0.3.0` and ad hoc tasks running the installed NIKA code; there `-N` means N seconds ago. Release `0.2.0` runs on its pinned [benchmark engine](../benchmarks/benchmark-configuration.md) even from a newer checkout, and that engine supports only raw traces and needs an absolute `start_time`; see [Release `0.2.0` queries](#release-020-queries).

Traces exist only for packets whose destination address is in `10.0.0.0/8`, the service range, such as HTTP requests from a client to a service's own address, and only for packets that reach a leaf switch; see [which packets carry INT-MD](#int-eligibility).

- **Raw traces.** `{"start_time":"-60"}` returns one page of traces from the last minute.
- **Port summaries.** `{"start_time":"-70","end_time":"-10","summary":true}` returns the first page of ten-second hop statistics per switch and egress port. See [how summaries select buckets](#port-summary-buckets).
- **Traces by egress port.** `{"start_time":"-180","summary":true,"egress_switch":"gateway_1"}` returns, per egress port on `gateway_1`, the number of [traces that include that port's hop](#count-traces-by-egress-port).
- **Traces by egress port for one switch.** `{"start_time":"-180","view":"delivery","egress_switch":"gateway_1"}` returns the same per-port counts and their total across the switch in a single unpaginated response covering the overlapping retained ten-second buckets; add `egress_port` to keep one port.

These previews use relative bounds that move with each request. To read every page of raw traces or summaries, restart at `offset=0` with fixed UTC bounds and follow the [pagination steps](#telemetry-query-reference); raw pages still rescan the live log, so log eviction can make pages skip or repeat traces.

#### Telemetry query reference

Use this reference to page through results and to interpret trace and port measurements across incident windows.

Raw and summary queries return pages. `limit` defaults to 20 rows per page. The server clamps it to 1 to 1000 rows and returns fewer rows on a page when needed so that the page's JSON fits in 7,000 characters; the rows it leaves out start the next page. This page limit is separate from, and smaller than, the gateway's [output limit](#tool-output-limit).

1. Choose fixed absolute UTC bounds for `start_time` and `end_time` from your session, for example `{"start_time":"2026-01-01T12:00:00Z","end_time":"2026-01-01T12:00:59Z","summary":true}`.
2. Keep the bounds, the query mode, the filters, and any `egress_switch` or `path_switch_id` fixed across pages.
3. Pass each `next_offset` as the next request's `offset`. Stop when `records` is empty and `next_offset` is `null`.

Raw pages start from the most recently received traces in the collector log, and each page lists its rows in reverse, so the last row of the first page is the most recent match. Each raw page rescans the live trace log, so log eviction can shift rows between pages and make an offset skip or repeat a trace.

If a raw trace alone exceeds the 7,000-character page limit, the response returns an `error` starting with `Trace exceeds the output budget`, the trace's identifiers in `trace.flow_id` and `trace.packet_id`, and a top-level `offset`. Continue from that `offset` plus one.

<a name="int-eligibility"></a>A gateway adds INT-MD to packets whose destination is in `10.0.0.0/8`, which covers the service addresses and unassigned addresses in the service subnets. Traffic through the virtual IP (VIP) carries no INT-MD. Each gateway, spine, and leaf switch on the path adds 16 bytes of hop metadata: its P4Runtime device ID, ingress and egress ports, hop latency, and queue occupancy. Each switch port has an INT MTU, 1500 bytes by default, that limits how far INT may grow an IPv4 packet on that port; 0 disables the check. The INT MTU affects packets even on a healthy fabric:

- The gateway adds the 16 bytes of INT headers only if the packet still fits within the INT MTU of its egress port. A larger packet carries no INT and produces no trace.
- A gateway or spine that cannot add its 16-byte hop within the INT MTU of its egress port sets the M flag and adds nothing, so the trace lacks that hop. The leaf removes the metadata before delivery, so it does not check the INT MTU.
- A switch that receives a packet with no hops left in its budget sets the E flag and adds nothing.

A lower INT MTU on a port has the same effects on smaller packets that leave through that port.

<a name="find-link-loss"></a>A packet dropped before it reaches a leaf also produces no trace. The P4 port counters still count it: [`p4rt_exec`](#p4--bmv2-kathara_bmv2_mcp_server) `counters` shows, for each switch port, the packets the pipeline received (`ingress`) and sent (`egress`), so comparing the two ends of a link can point to where packets disappear. The command reads the switches one after another, so traffic that crosses the link between the two reads also shifts the comparison.

**Raw traces (default).** Each record is the report of one packet that reached a leaf switch. `hop_sequence` lists the hops in path order, from the gateway to the leaf; the leaf's hop, when present, has `sink=true`. A leaf that sets the E flag adds no hop, so a trace without a `sink=true` entry still reached a leaf. `m` and `e` repeat the packet's M and E flags, and `trace_complete=true` means both are 0, so every switch added its hop. `packet_id` is the 16-bit IPv4 Identification field, so different packets of a flow can share it. Raw queries accept these exact-match filters:

| Parameter | Accepted value |
| --- | --- |
| `src`, `dst` | Source or destination IPv4 address as a string. |
| `src_port`, `dst_port` | Source or destination port as an integer. |
| `protocol` | IP protocol number as a string, such as `"6"` for TCP or `"17"` for UDP. |
| `flow_id`, `packet_id` | The corresponding identifier string from a trace row. |

Time bounds apply to `packet_timestamp`, the time the leaf exported the report, in Unix nanoseconds. For an exact edge, pass Unix nanoseconds, such as `"1767268859999999999"` for the last nanosecond before `2026-01-01T12:01:00Z`. The raw log is size-limited, so heavy traffic can evict traces whose interval is still covered by summaries and path counts.

<a name="port-summary-buckets"></a>**Port summaries (`summary=true`).** The collector groups the hops of received traces by receipt time into ten-second buckets, keeps about 15 minutes of them, and returns one row per port and bucket that received traces. A query selects every whole bucket that overlaps its inclusive bounds and silently omits expired buckets. Summary mode rejects flow and packet filters.

1. Choose fixed UTC bounds whose buckets are all still retained, and set `end_time` before the next bucket boundary, such as `2026-01-01T12:00:59Z`.
2. Wait about two seconds after the last selected bucket closes, so the collector has published its final counts. An open bucket holds a partial snapshot that can gain ports and shift rows between pages. The [collector implementation](../../src/nika/net_env/p4_dc_gateway/collector.py) describes when it publishes.
3. Read every page while those buckets remain retained.

To compare before and after an onset at 12:00:15 UTC, end the baseline at 12:00:09 and start the post-onset query at 12:00:20.

Each entry in a raw trace's `hop_sequence` and each summary row names the switch in `switch` and its P4Runtime device ID in `switch_id`. Data-plane BMv2 ports are numbered from one, so `egress_port` maps to `eth<port-1>`; for example, `switch="leaf_1"` and `egress_port=3` identify `leaf_1` interface `eth2`. Summary rows also carry `bucket_start_ns` and `bucket_end_ns`.

| Location | Field | Meaning |
| --- | --- | --- |
| Raw hop | `queue_occupancy` | Modeled virtual-queue depth of the egress port in packets, capped at 64. A gateway or spine reports the depth it used for its Explicit Congestion Notification (ECN) decision. |
| Raw hop | `hop_latency` | BMv2 ingress-to-egress interval, converted to nanoseconds. The virtual queue adds no queueing delay. |
| Raw trace | `ecn` | ECN codepoint of the packet when it reached the leaf. |
| Summary row | `report_count` | Traces received in the bucket that include this port's hop. |
| Summary row | `queue_occupancy_min`, `queue_occupancy_avg`, `queue_occupancy_max` | Minimum, average, and maximum reported queue depth in packets. |
| Summary row | `hop_latency_min`, `hop_latency_avg`, `hop_latency_max` | Minimum, average, and maximum reported hop latency in nanoseconds. |
| Summary row | `hop_latency_p95_upper` | Upper bound on the 95th percentile of hop latency, in nanoseconds. |
| Summary row | `ce_reports` | Traces counted in `report_count` whose packet already carried Congestion Experienced (CE) when it reached the leaf. If the packet entered the fabric without CE, a gateway or spine on the path marked it; the `queue_occupancy` statistics of the ports along the path can support that. |

##### Count traces by egress port

Add exactly one switch selector to a `summary=true` query: `egress_switch` (a switch name string such as `"gateway_1"`) or `path_switch_id` (its P4Runtime device ID as a JSON integer). Pass numeric IDs through `path_switch_id`; a quoted ID such as `"1"` in `egress_switch` is treated as a switch name and returns no rows. The server rejects a query that passes both. Each row names the port by `switch`, `switch_id`, and `egress_port`, and `with_sink` counts the traces in the selected [summary buckets](#port-summary-buckets) that crossed the port with that switch's hop. A port appears only when its count is positive. A switch that set the M or E flag added no hop, so its traces count for no port of that switch.

To read a whole switch in one response, set `view="delivery"` with the same switch selector instead of `summary=true`. The response lists each port's row under `ports` without `switch` and `switch_id`, and sums `with_sink` across those ports. Add `egress_port` to keep a single BMv2 port. The delivery view ignores `limit` and `offset`, and, like summary mode, it rejects flow and packet filters.

##### Release `0.2.0` queries

The engine pinned by release `0.2.0` returns raw traces only and needs an absolute `start_time`; it reads `-60` as a Unix time before 1970, so the lower bound falls before the session and the query is not limited to the last minute. `end_time` is optional and also absolute. To query a fixed window, pass both bounds in UTC from your session:

```json
{"start_time":"2026-01-01T12:00:00Z","end_time":"2026-01-01T12:01:00Z"}
```

The result is a flat list of up to `limit` traces (default 100, clamped to 1 to 1000) with no `offset`. When it reaches that effective limit or the gateway [truncates](#tool-output-limit) it, narrow the time window or add flow and packet filters and query again. In a multi-trace result the gateway can omit a trace larger than its limit entirely. Querying that trace alone by `flow_id` and `packet_id` can return a head-and-tail text preview, which may not be valid JSON, and no narrower query returns the complete trace.

This engine differs from the reference above:

- It runs [INT-MX](../../GLOSSARY.md#int-mx) instead of INT-MD: every switch on the path exports its own hop report, and the collector groups reports with the same `flow_id` and `packet_id` into a trace. A trace with `sink_seen=false` lacks a report from the leaf; its last hop is the most recently timestamped report, which need not be the last switch the packet reached. Its hops also carry `ingress_timestamp`, `egress_timestamp`, and per-hop `ecn`, `m`, and `e`, and its gateways never set M; a packet that would exceed the INT MTU carries no INT.
- It searches only the latest 10,000 collector log entries, so under heavy traffic an older window can return few or no traces.
- It has no summaries or path counts, and its hop reports omit `switch`.
- Its exporter hard-codes `queue_occupancy` to 0, so the value says nothing about queue depth.
- Its `hop_latency` is the time between the exporter's captures of the packet on the switch's ports, not the BMv2 ingress-to-egress interval. When the exporter saw no ingress capture, it reports `ingress_port` and `hop_latency` as 0, which marks a missing measurement.

### NetFlow (`kathara_netflow_mcp_server`)

Call `flow_records` to read individual flow records in a time window, for example `start_time="-600"` (the default) for the last ten minutes. To narrow the results, pass `exporter` (a device name) and an nfdump `filter` such as `proto udp and dst ip 10.254.0.6`. Records include TCP flags and DSCP when the exporter reports them. Each record also carries the input interface name (`in_if_name`) and the topology neighbors on that interface (`link_peers`).

To sum traffic by group, call `flow_top_talkers` with `aggregate_by`, a list of keys from `router`, `inif`, `outif`, `proto`, `srcip`, `dstip`, `srcport`, `dstport`, `tos`, `nexthop`, `srcas`, and `dstas`, or subnet keys such as `srcip4/24`. Groups always keep their exporting device. `order_by` ranks the groups by `bytes` (the default), `packets`, `flows`, `pps`, `bps`, or `bpp`, and `limit` sets how many are returned.

| Tool | Purpose |
| --- | --- |
| `flow_coverage` | Lists flow exporters, unsupported nodes, and the newest record time of each exporter. |
| `flow_conversations` | Pairs forward and reverse counters per conversation on one `exporter`. |
| `flow_timeline` | Returns flow byte, packet, or flow rates per node over time, optionally split by `proto` or `in_if`. |
| `flow_current_load` | Compares each exporter's latest rate with its rolling average. |
| `nfdump` | Runs a read-only nfdump query with an allowlisted set of options and one filter expression. |

Each record is one exporter's observation of the traffic it received. Several exporters can independently record the same flow, and a long-lived flow can produce several records per exporter because exporters periodically export active flows. Any one exporter can also miss a flow, so a missing record alone does not show that a flow avoided that device. Sampled exporters miss short flows. The containerized SR Linux datapath sends sFlow interface counters but no packet samples, so SR Linux exporters produce no flow records, and `flow_coverage` shows no newest record for them. Records become queryable about 20 seconds after the traffic.

NIKA reads each exporter's interface table when telemetry starts, before any failure is injected, so names and peers describe the healthy network. An interface that a failure removes keeps its recorded name. `in_if_name` is empty and `link_peers` is an empty list when the index is not in that table, for example for an interface created later. The index in `in_if` depends on the exporter:

| Exporter | `in_if` |
| --- | --- |
| FRR and other Linux devices | Kernel ifindex |
| SONiC | Kernel ifindex of an `Ethernet<N>` port |
| OVS in `sdn_l3_clos` | OpenFlow port |
| Containerlab SR Linux | Interface `ifindex` from SR Linux state |
| Kathara RouterOS | Traffic-flow interface index |

### Prometheus (`kathara_prometheus_mcp_server`)

Enable `prometheus` [telemetry](../operations/network-scenarios.md#telemetry) for device metrics, `netflow` for flow counters, or `pingmesh` for endpoint probes. Each kind makes `prometheus_query` available in an ad hoc session. Pass a PromQL expression for an instant query, or set `start_time` (for example `"-600"`) and `step` for a range query. `limit` caps the number of series returned.

For device metrics, `node` identifies the device, `device` names an interface, and `neighbor` identifies a BGP peer. Kathara scrapes device exporters every 5 seconds. SR Linux and SONiC use a 15-second interval. Query `up` to see whether a device answers its scrape.

| Query | What it shows |
| --- | --- |
| `node_network_up == 0` | Linux interfaces that are down |
| `rate(node_network_receive_bytes_total{node="chinng"}[30s])` | Receive rate on one Linux node |
| `frr_bgp_peer_up{node="leaf_1"}` | FRR BGP session |
| `openflow_port_rx_bytes{node="leaf_1"}` | OVS port counters |
| `p4_ingress_packets{node="spine_1"}` | BMv2 pipeline counters |
| `histogram_quantile(0.95, sum by (node, port, le) (rate(int_queue_occupancy_packets_bucket[1m])))` | Estimated 95th percentile of the queue occupancy each `p4_dc_gateway` switch port reported over the last minute |
| `rate(int_m_flag_traces_total[1m])` | Average INT traces per second, per leaf over the last minute, that lack a hop because a switch had no INT MTU room |
| `srl_interface_in_packets{node="leaf1"}` | SR Linux interface packets |
| `srl_bgp_peer_up{node="leaf1"}` | SR Linux BGP session |
| `sonic_interface_in_packets{node="leaf1"}` | SONiC port packets |
| `xr_interface_in_packets{node="router1"}` | XRd interface packets |
| `xr_bgp_peer_up{node="router1"}` | XRd BGP session |
| `routeros_interface_rx_packets{node="router1"}` | RouterOS interface packets |
| `probe_success{expected="reachable"} == 0` | Failed PingMesh endpoint probes among the targets probed recently; rotated targets can be missing |
| `probe_success{expected="isolated"} == 1` | Endpoint pairs that the design isolates but that answer, among the targets probed recently |

Linux nodes export the network stack: `node_network_*`, `node_netstat_*`, `node_sockstat_*`, `node_nf_conntrack_*`, and `node_arp_*`. FRR also exports `frr_bgp_peer_up` and `frr_bgp_peer_prefixes`. OVS exports `openflow_port_*`. P4 fabrics export `p4_ingress_*` and `p4_egress_*`, and on the gateway pipeline SYN and non-SYN flow totals. The `p4_dc_gateway` INT collector exports the [INT metrics](#int-metrics) `int_*`. SR Linux exports `srl_interface_*` and `srl_bgp_peer_up`. SONiC exports `sonic_interface_*` port counters from COUNTERS_DB, which `show interfaces counters` also reads, plus `frr_bgp_peer_up` and `frr_bgp_peer_prefixes`. XRd exports `xr_interface_*` and `xr_bgp_peer_*`. RouterOS exports `routeros_interface_*` and `routeros_bgp_peer_up`.

<a name="int-metrics"></a>On `p4_dc_gateway`, the INT collector summarizes the [INT-MD packet traces](#telemetry-kathara_telemetry_mcp_server) it receives as Prometheus metrics. Hop metrics carry the reporting switch in `node` and its BMv2 egress port in `port`, the same labels as `p4_egress_packets`; trace counters carry the leaf that exported the trace in `node`.

| Metric | Type | Meaning |
| --- | --- | --- |
| `int_hop_latency_nanoseconds` | Histogram | Hop latency each switch reported, by egress port. |
| `int_queue_occupancy_packets` | Histogram | Virtual-queue depth each switch reported, by egress port. |
| `int_traces_total` | Counter | Packet traces the collector received, by the leaf that exported them. |
| `int_complete_traces_total` | Counter | Traces in which every switch added its hop. |
| `int_m_flag_traces_total` | Counter | Traces with the M flag: a switch had no INT MTU room for its hop. |
| `int_e_flag_traces_total` | Counter | Traces with the E flag: the hop budget ran out. |

The metrics count only packets that reached a leaf, so a packet dropped on the way adds nothing. A switch that set the M or E flag added no hop, so its port metrics leave that packet out. Use `int_query_telemetry` to inspect individual traces.

To look for a link that drops packets, graph the difference between the sending port's egress count and the receiving port's ingress count over the incident window, such as `p4_egress_packets{node="gateway_1",port="2"} - on() p4_ingress_packets{node="spine_1",port="1"}`. The P4 exporter lists only ports with nonzero counts, and a restarted switch starts its counters from zero, so a missing series does not show a count of zero; while either series is missing, the difference is unknown. Before you rely on the graph, query the two counters separately, check that the two ports are the ends of one link, and check that `time() - node_textfile_mtime_seconds{node="fabric_mgr",file=~".*p4.prom"}`, the age of the counter file `fabric_mgr` rewrites every few seconds, stayed small over the window. If the counter file was missing or stale, the counts are unknown. Leave out any window in which either counter decreased, as after a switch restart: for a five-minute window, evaluate `resets(p4_egress_packets{node="gateway_1",port="2"}[5m])` and `resets(p4_ingress_packets{node="spine_1",port="1"}[5m])` at the window end and require both to be zero. Use the graph to screen for suspect links. The two switches' counters are read one after another, so traffic between the reads, and a change in traffic, can widen the gap on a healthy link; a gap that keeps rising while traffic stays steady points to loss.

With `netflow` telemetry, the collector exports `netflow_flows_total`, `netflow_packets_total`, and `netflow_bytes_total`, labeled with `node`, `proto`, and `in_if`. Each exporter counts the traffic it sees, so a sum across nodes adds the bytes and packets observed at every hop; it does not count unique end-to-end flows.

With `pingmesh` telemetry, Prometheus scrapes the blackbox exporters on the endpoints every 15 seconds, and each scrape probes the targets in the current rotation. `probe_success` and `probe_duration_seconds` identify a probe by `source`, `target`, and `module` (`icmp`, `tcp_connect`, `http`, or `dns`) instead of `node`, and `expected` is `reachable` or `isolated` according to the environment design. `probe_duration_seconds` includes connection retries, so it is not a packet-loss measurement. When the probe budget cannot cover every target in one scrape, PingMesh rotates through them; `pingmesh_candidate_targets`, `pingmesh_active_targets`, `pingmesh_coverage_window_seconds`, and `pingmesh_probe_budget_per_second` report the target count, the targets in the current rotation, the time to cover every target, and the budget.

Read the recorded samples of one pair with a range selector, for example `prometheus_query(query='probe_success{source="client_1_1",target="web_1",module="tcp_connect"}[10m]')`. Each entry in the returned `values` is one recorded probe as `[timestamp, value]`. `limit` and the [tool output limit](#tool-output-limit) cap how many series one call returns, so select one `source` and `target` instead of the whole mesh.

- **When a probe changed state.** Read one pair and module over a window at least as long as `pingmesh_coverage_window_seconds`. To search earlier samples, set a fixed UTC `end_time` and omit `start_time`. If a response is truncated, split the interval into shorter, overlapping range selectors with fixed UTC end times until each response fits. Combine the complete samples by timestamp and discard duplicates. Consecutive samples with different values bracket the change. If either side is missing, report that the change time is unknown. Range queries with `start_time` and `step` can repeat a sample across steps.
- **Current state.** A latest sample of `1` newer than `pingmesh_coverage_window_seconds` means the probe succeeded, a fresh `0` means it failed, and a missing or older sample leaves the pair unknown.
- **Network or service.** `tcp_connect` probes NIKA's TCP responder on port 9116 of the target, not the target's service. `http` and `dns` probes exercise the service itself, so their failures can come from the service rather than the network; compare them with the `icmp` and `tcp_connect` probes of the same pair before diagnosing reachability. The `dns` probe checks DNS responsiveness by querying `localhost` and accepting `NOERROR`, `NXDOMAIN`, and `REFUSED`, so `probe_success=1` does not confirm correct name resolution; query the affected domain directly when diagnosing resolution failures or wrong answers.
- **Missing samples.** `up{job="pingmesh"} == 0` lists scrapes failing now. For an earlier window, read the recorded `up{job="pingmesh"}` samples with a range selector, because failed scrapes leave pairs without samples.

### Syslog (`kathara_syslog_mcp_server`)

Call `syslog_query` with a time window, for example `start_time="-600"` for the last ten minutes. Pass `host` for one device, `program` for a syslog tag such as `bgpd`, and `contains` for a message substring. Rows are `{time, host, program, message}`. Linux and OVS devices forward `/dev/log` over the management VRF after FRR `log syslog`. SR Linux sends syslog over UDP 514 from the mgmt network-instance on the environment's management network. SONiC's rsyslogd forwards over the same management network. XRd uses that Linux forwarder because extra Kathara NICs stay on Linux. RouterOS uses a remote logging action. The server is selected when a session enables `syslog` [telemetry](../operations/network-scenarios.md#telemetry).

### Kubernetes (`k8s_mcp_server`)

Call `k8s_list_events(namespace=..., limit=...)` for event evidence. Pass `field_selector` to filter events, or `all_namespaces=true` for cluster-wide events. It returns one JSON object per event. Use `exec_shell` on `controller` for other Kubernetes operations, such as `kubectl get nodes --no-headers`, `kubectl describe pod ...`, or `kubectl logs ... --tail=20`. Set a longer timeout for slow API calls. The server is selected when `nika.k8s.access` is `auto` or `mcp`; `kubectl_only` omits it.

## Capture packets

In sessions that use the installed NIKA code, capture uses `dumpcap` or `tcpdump` on the node and leaves the interface's promiscuous mode unchanged. Inspection uses the node's `tshark` when available; otherwise NIKA runs it in a temporary container using its base image. No host `tshark` installation is needed.

1. Call `packet_capture_start(device, interface, capture_filter=..., max_duration_sec=..., max_packets=...)`. It returns a `capture_id`.
2. Run traffic with `exec_shell`, `active_tcp_probe`, or the scenario's traffic workflow.
3. Call `packet_capture_stop(capture_id)`.
4. Call `packet_capture_inspect(capture_id, view="summary")` for an overview. From release `0.3.0` onward and on the current engine, pass `display_filter` with Wireshark syntax to narrow any view. On the `0.2.0` engine, use the `packets` or `protocol` view for filtered evidence because `display_filter` does not constrain `summary`, `conversations`, `endpoints`, or `expert` statistics.

Use `limit` and `offset` to page through `packets`, `protocol`, or `expert` results. Each page returns up to 50 items. The `protocol` view requires a protocol name and counts only matching packets. For example, call `packet_capture_inspect(capture_id, view="protocol", protocol="tcp", limit=10, offset=0)`. If `truncated` is true, use `offset=10` for the next page. The `expert` view groups findings and reports each group's `frequency`.

The `0.1.0` engine has no packet capture tools. The `0.2.0` engine returns up to 200 `expert` items in one response without `frequency` and ignores `limit` and `offset` for that view. In its `protocol` view, `total_available` counts packets before the protocol name filter.

Set bounded duration and packet limits. The capture and metadata remain on the node; the stop result includes the container path.

A valid capture with zero packets still returns an artifact. If no nonempty capture file exists, stopping fails and marks the capture as failed; start a new capture rather than inspecting the failed one.

`interface` must exist on the node; otherwise `packet_capture_start` fails and lists the node's interfaces. On SR Linux nodes, `ethernet-1/N`, `ethernet-1/N.0`, `e1-N`, and the plan name `eth{N-1}` all capture on data port `e1-N`, which carries both transit and control-plane traffic. On SONiC nodes, port `EthernetN` captures on the container data interface `eth{N/4+1}` that carries it, the same interface the topology names.

With the installed NIKA code, IOS XR port names `GigabitEthernet0/0/0/N` and `Gi0/0/0/N` both select `ethN`. On RouterOS, use the physical data port name (such as `ether2`). NIKA maps it to the container interface for that environment.

## Tool output limit

Some tool results, such as long command output, full routing tables, device logs, or event lists, can run to hundreds of kilobytes. One such result could fill the model's context window and end the trial for a reason unrelated to the diagnosis. The MCP gateway therefore passes at most 10,000 characters of each tool result's text to the agent.

The limit is part of what the agent observes, like the tool list and the phase rules, so every agent gets the same one and each release's [benchmark engine](../../specs/benchmark-contracts.md#c-agent-interface) fixes it. A larger or disabled limit would change the task and make scores incomparable, so NIKA has no setting for it.

The limit is a ceiling, not context management. To read less, an agent asks for less: `prometheus_query`, `syslog_query`, `flow_records`, `flow_top_talkers`, and `k8s_list_events` take a `limit`; `packet_capture_start` takes a capture filter, `max_packets`, and `max_duration_sec`, and `packet_capture_inspect` takes a display filter and a `limit`; and `exec_shell` commands can pipe through `head` or `grep`. Deciding what stays in the model's context across calls is the harness's job, because only the harness knows its model's context window.

The truncation warning and elision markers are added on top of that limit, and non-text content is not counted. Text over the limit keeps its first and last 5,000 characters and reports how many were elided. List results, such as `prometheus_query`, `syslog_query`, and `k8s_list_events`, keep whole items from both ends and report how many items were elided. Each kept item therefore stays valid JSON. If neither the first nor the last item fits, the result is truncated by characters instead. Both cases start with the same warning that the output was truncated.

On the current engine, a JSON result with a `rows` list keeps its other fields and as many rows as fit, and reports `omitted_rows`. The gateway removes `structuredContent` from every truncated result, so read these fields from the text block after the warning.

| Truncated response | How to continue |
| --- | --- |
| `next_offset` advanced past the kept rows | Pass the returned `next_offset` as the next request's `offset` and keep the other arguments unchanged. For a time-bounded query, replace relative bounds such as `start_time="-60"` with fixed UTC times before the first page, as in the [INT pagination steps](#telemetry-query-reference). |
| `"rows": []` and `next_offset` unchanged | Narrow the query; the first row does not fit with the response fields. |
| No `next_offset`, as with `flow_records` and `flow_top_talkers` | Use a smaller `limit`, a narrower filter, or a shorter time window. |

## Submit a diagnosis

In the [submission phase](agent-reference.md#shared-run-contract), `task_mcp_server` exposes `submit`. Read `resource_id` and `fault_type` values from the frozen submission context, then call `submit` with `is_anomaly` and `root_causes: [{resource_id, fault_type}, ...]`. The server accepts only catalog IDs. See [Root-cause ground truth and scoring](../benchmarks/root-cause-evaluation.md).
