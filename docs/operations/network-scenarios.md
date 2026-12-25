# Network scenario reference

To choose an environment, find the network you want to diagnose in the [environment catalog](#environment-catalog) and check its backend and size options. To list the environment IDs in your checkout:

```shell
uv run nika env list
```

For example, start a small data-center Clos after [installing NIKA](installation.md). The command prints a session ID. Use it to inspect the session and to close just that environment.

```shell
uv run nika env run dc_clos -s s
uv run nika session inspect --session_id SESSION_ID
uv run nika session close --session_id SESSION_ID
```

<a id="scenario-catalog"></a>

## Environment catalog

Each environment ID links to its guide, which describes the topology, traffic, and verification.

| Environment ID | Backend | Size | Router platforms (`--device-profile`) | Network |
| --- | --- | --- | --- | --- |
| [`dc_clos`](scenarios/clos-datacenter.md#dc_clos) | Kathará or Containerlab | `s`, `m`, `l` | Kathará: `frr`, or `iosxr` or `routeros` at `s`; Containerlab: `nokia_srlinux` or `sonic` | eBGP Clos with DNS and HTTP leaf services |
| [`min3clos`](scenarios/clos-datacenter.md#min3clos) | Containerlab | Fixed | `nokia_srlinux` or `sonic` | Five-node eBGP Clos |
| [`campus_lan`](scenarios/campus-enterprise.md#campus-lan-scenario) | Kathará | `s`, `m`, `l` | `frr` or `iosxr`; `routeros` at `s` only | Hierarchical campus LAN with DHCP, DNS, and a load-balanced server farm |
| [`enterprise_branch`](scenarios/campus-enterprise.md#enterprise-branch-vpn-scenario) | Kathará | `s`, `m`, `l` | `frr` or `iosxr`; `routeros` at `s` only | Hub-and-spoke enterprise WAN: provider underlay, WireGuard and eBGP overlay, per-role VRFs |
| [`sdn_l3_clos`](scenarios/programmable-sdn-p4.md#sdn_l3_clos) | Kathará | `s`, `m`, `l` | | ONOS and Open vSwitch L3 Clos with SELECT ECMP |
| [`p4_dc_fabric`](scenarios/programmable-sdn-p4.md#p4_dc_fabric) | Kathará | `s`, `m`, `l` | | BMv2 L3 Clos under P4Runtime with ActionSelector ECMP |
| [`p4_dc_gateway`](scenarios/programmable-sdn-p4.md#p4_dc_gateway) | Kathará | `s`, `m`, `l` | | Gateway-spine-leaf BMv2 fabric with [INT-MD](../../GLOSSARY.md#int-md), ECN, and a stateful load balancer |
| [`isp_<topology>`](scenarios/isp-wan-vendor.md#sndlib-isp-scenarios) (SNDlib) | Kathará or Containerlab | Fixed | `frr`, `iosxr`, `routeros`, `nokia_srlinux`, or `sonic` | One SNDlib backbone per ID with IS-IS or OSPF and optional BGP |
| [`isp_<topology>`](scenarios/isp-wan-vendor.md#topology-zoo-isp-scenarios) (Topology Zoo) | Kathará | Fixed | `frr`, `iosxr`, or `routeros` | One Topology Zoo backbone per ID; not used in generated benchmarks |
| [`isp_*_ebgp_rpki`, `isp_*_ebgp_rtbh`](scenarios/isp-wan-vendor.md#named-isp-specials) | Kathará | Fixed | `frr` | Named eBGP backbones with offline RPKI or RTBH blackholing |
| [`iosxr_simple_bgp`](scenarios/isp-wan-vendor.md#ios-xr-simple-bgp-scenario) | Kathará | Fixed | IOS XR only | Two Cisco XRd routers with eBGP and two PCs |
| [`routeros_simple_bgp`](scenarios/isp-wan-vendor.md#routeros-simple-bgp-scenario) | Kathará | Fixed | RouterOS only | Two MikroTik RouterOS routers with eBGP and two PCs |
| [`k8s_lab`](scenarios/kubernetes-ai.md#k8s_lab) | Kathará | `s`, `m`, `l` (default `m`) | | FRR fat-tree around a k3s cluster of 4, 6, or 9 nodes |
| [`llmd_lab`](scenarios/kubernetes-ai.md#llmd_lab) | Kathará | `s`, `m`, `l` (default `m`) | | L2 k3s cluster of 4, 6, or 9 nodes with simulated llm-d inference |

Pass `-s s`, `-s m`, or `-s l` to an environment that has sizes; only `k8s_lab` and `llmd_lab` default to `m`. Fixed environments reject a size. Each ISP topology is its own environment ID, such as `isp_abilene`, and its `s`, `m`, or `l` size is metadata for benchmark sampling only.

### Environment guides

- <a id="data-center-clos-scenario"></a>[Data-center Clos environments](scenarios/clos-datacenter.md): `dc_clos`, `min3clos`, and their shared Clos design
- <a id="campus-lan-scenario"></a>[Campus and enterprise environments](scenarios/campus-enterprise.md): `campus_lan` and `enterprise_branch`
- [Programmable SDN and P4 environments](scenarios/programmable-sdn-p4.md): `sdn_l3_clos`, `p4_dc_fabric`, and <a id="p4_dc_gateway"></a>[`p4_dc_gateway`](scenarios/programmable-sdn-p4.md#p4_dc_gateway)
- [ISP backbone and vendor router environments](scenarios/isp-wan-vendor.md): ISP backbones, the vendor eBGP pairs, and the IOS XR, RouterOS, SR Linux, and SONiC platforms
  - <a id="sndlib-isp-scenarios"></a>[SNDlib ISP scenarios](scenarios/isp-wan-vendor.md#sndlib-isp-scenarios)
  - <a id="ios-xr-simple-bgp-scenario"></a>[IOS XR simple BGP scenario](scenarios/isp-wan-vendor.md#ios-xr-simple-bgp-scenario) and <a id="native-ios-xr-routers"></a>[native IOS XR routers](scenarios/isp-wan-vendor.md#native-ios-xr-routers)
  - <a id="routeros-simple-bgp-scenario"></a>[RouterOS simple BGP scenario](scenarios/isp-wan-vendor.md#routeros-simple-bgp-scenario), <a id="install-the-routeros-image"></a>[install the RouterOS image](scenarios/isp-wan-vendor.md#install-the-routeros-image), and <a id="run-other-environments-on-routeros-routers"></a>[run other environments on RouterOS routers](scenarios/isp-wan-vendor.md#run-other-environments-on-routeros-routers)
  - <a id="sonic-routers-on-containerlab"></a>[SONiC routers on Containerlab](scenarios/isp-wan-vendor.md#sonic-routers-on-containerlab)
- [Kubernetes and AI inference environments](scenarios/kubernetes-ai.md): `k8s_lab` and `llmd_lab`

---

The rest of this page covers what every environment shares: backend requirements, concurrency, traffic, and telemetry.

## Backend requirements

| Backend | Needs |
| --- | --- |
| Kathará | Docker, `iptables`, Kathará 3.9 or later in the 3.x series and its [network plugins](installation.md#default-install) |
| Containerlab | Docker, `clab`; `gnmic` for SR Linux routers and for telemetry; passwordless `sudo` for host `ip` and `tc` |

Containerlab deploys Nokia SR Linux unless you pass `--device-profile sonic`. Set up [passwordless sudo for Containerlab](installation.md#allow-passwordless-sudo-for-containerlab) so NIKA can connect links and inject faults on the host.

Both backends connect each data interface to a port on the Docker host and apply [link impairments](failures.md#link--interface) to those host ports, so the injection rules stay outside the nodes that agents inspect. NIKA disables transmit checksum offload on data interfaces so that receivers detect corrupted packets.

[IOS XR](scenarios/isp-wan-vendor.md#install-the-xrd-image) and [RouterOS](scenarios/isp-wan-vendor.md#install-the-routeros-image) routers need an image you supply, and [SONiC](scenarios/isp-wan-vendor.md#sonic-routers-on-containerlab) needs a host that runs amd64 containers.

### Concurrency and `--batch-size`

Use [benchmark settings](configuration.md#benchmark-settings) to size the two trial queues. Increase `--batch-size` for light environments. Raise `--heavy-batch-size` only when the host can run several heavy environments at once.

Check these host limits before you increase concurrency:

- `k8s_lab` and `llmd_lab` run privileged k3s nodes. Concurrent environments exhaust host inotify capacity and the k3s server exits. `iosxr_simple_bgp` needs the same raised limits. See [Host inotify limits too low](troubleshooting.md#host-inotify-limits-too-low-k3s--xrd).
- Every environment adds entries to the host's shared neighbor table. Large or concurrent environments overflow the kernel default and drop packets at random. See [Host neighbor table overflows](troubleshooting.md#host-neighbor-table-overflows-large-or-concurrent-labs).
- Containerlab environments configure SR Linux over gRPC. Under concurrent load, SR Linux rejects keepalives (`ENHANCE_YOUR_CALM`, `too_many_pings`) and `clab deploy` fails; NIKA retries the deployment once. Within one deployment, `nika.lab.containerlab_max_workers` (default `2`) limits how many nodes Containerlab creates at once. Lower it if deployment runs out of memory; see [Containerlab deploy OOM](troubleshooting.md#containerlab-deploy-oom-on-memory-tight-hosts).

## Business traffic

Many faults only hurt traffic that is flowing: a NAT that drops live sessions, a QoS policy that demotes voice, a receive window that slows downloads. Every built-in environment therefore declares the traffic its users and services generate. NIKA starts this business traffic at every session start, after verification and before any fault is injected, so healthy and faulty tasks carry the same traffic. The programs run on Linux hosts and servers, so the traffic crosses vendor routers the same way it crosses FRR.

Some incidents start traffic of their own after injection: `tcp_syn_flood_attack` launches SYN generators, and `web_dos_attack` and `load_balancer_overload` start ApacheBench workers. Those generators belong to the injected incident, not the environment; see the [failure reference](failures.md#registered-failures). To declare business traffic in a custom environment, see [Generate traffic](../development/creating-benchmark-tasks.md#generate-traffic).

### Background traffic profiles

Business traffic differs between environments because each one models its own users. To compare agents under the same kind of load in every environment, or to stress an environment with a known pattern, add a background traffic profile. It runs for the whole task between the hosts and servers that PingMesh probes. Each sender appears as a backup agent (`backup-agent`) uploading over HTTP to object stores (`object-store`, port 7480); `incast` adds a search service (`search-frontend`, `search-shard`) that answers over UDP. On Kubernetes nodes, the programs run in host-network pods in the `backup` namespace.

Select a profile in a [benchmark configuration](../benchmarks/benchmark-configuration.md) task with `traffic:`, as a pattern name or a mapping, or pass the same settings to `nika env run`:

```yaml
cases:
  - scenario: dc_clos
    topo_size: s
    failure: link_down
    traffic:
      pattern: gravity
      flow_sizes: hadoop
      load_mbps: 2
    inject:
      host_name: leaf_1
      intf_name: eth1
```

```shell
uv run nika env run dc_clos -s s --traffic gravity,flow_sizes=hadoop,load_mbps=2
```

A profile combines a traffic matrix, a flow-size distribution, and Poisson flow arrivals:

| `pattern` | Traffic matrix | Typical use |
| --- | --- | --- |
| `uniform` | Every permitted host pair gets the same load ([pFabric](https://dl.acm.org/doi/10.1145/2486001.2486031), [HPCC](https://dl.acm.org/doi/10.1145/3341302.3342085), [Homa](https://dl.acm.org/doi/10.1145/3230543.3230564)) | Data-center fabrics |
| `gravity` | Each host draws an exponential sending and receiving mass; a pair's load is the product ([Roughan, CCR 2005](https://dl.acm.org/doi/10.1145/1096536.1096551)) | WAN and ISP backbones without measured demands |
| `demand` | The environment's measured demand matrix; ISP environments map the SNDlib matrix to their edge hosts | SNDlib ISP backbones |
| `permutation` | Every host sends to exactly one other host ([VL2](https://dl.acm.org/doi/10.1145/1592568.1592576)) | Bisection and path-diversity load |
| `hotspot` | `hot_fraction` of the load goes to `hotspots` receivers, the rest is uniform | Popular servers in campus and enterprise networks |
| `incast` | `uniform` TCP flows plus synchronized UDP replies: every `incast_period_sec`, `fan_in` hosts each answer one receiver's query with `incast_kb` ([DCTCP](https://dl.acm.org/doi/10.1145/1851182.1851192)). The defaults add about 1 Mbit/s on top of `load_mbps`. | Shallow-buffer and fan-in congestion |

| Field | Default | Meaning |
| --- | --- | --- |
| `flow_sizes` | `websearch` | Flow-size distribution: `websearch` ([DCTCP](https://dl.acm.org/doi/10.1145/1851182.1851192)), `datamining` ([VL2](https://dl.acm.org/doi/10.1145/1592568.1592576)), or `hadoop` ([Roy et al., SIGCOMM 2015](https://dl.acm.org/doi/10.1145/2785956.2787472)) |
| `load_mbps` | `4` | Offered TCP load summed over all senders, in Mbit/s; `incast` replies come on top. Keep it well below the environment's link rates. |
| `max_flow_kb` | `2048` | Larger flows are clipped to this size. |
| `max_flow_kbps` | unset | Rate each flow is paced to. Unset sends each flow as fast as TCP allows. |
| `seed` | `1` | Seed of the matrix, arrivals, and flow sizes |
| `hotspots`, `hot_fraction` | `1`, `0.5` | `hotspot` receivers and their fraction of the load |
| `fan_in`, `incast_kb`, `incast_period_sec` | `8`, `32`, `2` | `incast` responders, the KB each returns, and seconds between queries |
| `diurnal_period_sec`, `diurnal_amplitude` | unset, `0.5` | When set, the arrival rate follows a sine of this period and relative amplitude |

Host pairs that the environment isolates by design, such as guest LANs or separate autonomous systems, carry no profile traffic. A `demand` profile fails at session start when the environment has no demand matrix. When a router platform or the environment limits path capacity, NIKA lowers the load and incast bursts to 15% of that capacity and paces each flow to that rate. The `env_traffic` event logs the values that ran. A profile is part of the task identity, so the same fault with and without a profile counts as two tasks.

### Baseline traffic in generated tasks

Every task that `nika benchmark generate` writes to the working pool runs a background traffic profile, so faulty and healthy tasks carry the same kind of load. Because the profile is the same for every failure, it says nothing about which fault, if any, the agent faces. Each environment declares its baseline: `uniform` at 1 Mbit/s, or `gravity` at 1 Mbit/s for ISP backbones. A failure can replace the baseline for its own tasks, but any difference hints at the failure class, so no current failure does.

Benchmark releases keep their tasks as published: a task without `traffic:`, such as every task of release 0.2.0, runs without a profile.

## Telemetry

Agents can investigate an environment with the evidence operators read from monitoring systems: flow records (`netflow`: NetFlow, IPFIX, or sFlow), device metrics (`prometheus`), endpoint reachability and latency probes (`pingmesh`), and `syslog`. Telemetry runs on Kathará and Containerlab. Repeat `--telemetry` to add kinds:

```shell
uv run nika env run dc_clos -s s --telemetry pingmesh --telemetry syslog
```

In a benchmark task, list the kinds under `telemetry:`, for example `telemetry: [pingmesh]`. A task with telemetry has a different task ID from the same environment and incident without it.

| Kind | Collector | Agent tool |
| --- | --- | --- |
| `netflow` | `nfcapd` (IPFIX, NetFlow) or `sfcapd` (sFlow); records become queryable about 20 seconds after the traffic | [`flow_records`, `flow_top_talkers`](../agents/mcp-servers.md#netflow-kathara_netflow_mcp_server) |
| `prometheus` | Prometheus | [`prometheus_query`](../agents/mcp-servers.md#prometheus-kathara_prometheus_mcp_server) |
| `pingmesh` | Prometheus scrapes blackbox exporters on the endpoints | [`prometheus_query`](../agents/mcp-servers.md#prometheus-kathara_prometheus_mcp_server) (`probe_success`, `probe_duration_seconds`) |
| `syslog` | rsyslogd (UDP 514) | [`syslog_query`](../agents/mcp-servers.md#syslog-kathara_syslog_mcp_server) |

For `netflow`, `prometheus`, and `syslog`, NIKA selects the eligible devices (for `prometheus`, see [below](#which-devices-export-prometheus-metrics)), probes each one at runtime, and configures only the exporters it supports. If no device supports a requested kind, the environment still deploys without that data. `telemetry_configured` in the session log lists, for each kind, the versions found and the eligible devices left unconfigured.

PingMesh probes between the declared endpoints that have a data-plane IPv4 address and an image with the blackbox exporter and NIKA's TCP responder; k3s nodes run them in pods. `pingmesh_endpoint_supported` is `0` for a declared endpoint that cannot probe. A recorded `0` is a failed probe, while a pair with no `probe_success` samples in the queried window has an unknown state; see the [PingMesh scrape checks](../agents/mcp-servers.md#prometheus-kathara_prometheus_mcp_server).

### Telemetry exporters by platform

Each eligible device exports the kinds its platform supports:

| Platform | `netflow` | `prometheus` | `syslog` |
| --- | --- | --- | --- |
| Kathará FRR (`nika/frr`) | IPFIX | node_exporter and BGP gauges | `/dev/log` forwarder |
| Kathará Linux, NGINX, k3s, and ONOS nodes | not exported | node_exporter | `/dev/log` forwarder |
| SDN Open vSwitch | OVS NetFlow | OpenFlow port counters | `/dev/log` |
| P4 BMv2 (`nika/p4`) | not exported | node_exporter for kernel interfaces, and pipeline counters labeled with the switch name | `/dev/log` from `fabric_mgr` |
| Containerlab SR Linux | interface counters only, no flow records | gNMI interfaces and BGP | UDP 514 |
| Containerlab SONiC | IPFIX | COUNTERS_DB ports and BGP gauges | rsyslog |
| Containerlab Linux hosts and servers | not exported | node_exporter | not exported |
| IOS XR (XRd) | not exported | interfaces and BGP | `/dev/log` forwarder |
| RouterOS | traffic-flow v9 | interfaces and BGP | remote logging |

node_exporter reports interface, netstat, socket, conntrack, and ARP counters of the device's own network namespace, plus the BGP gauges and P4 pipeline counters listed above. It does not report CPU, memory, or disk. Interface and ARP metrics leave out the management interface, while netstat and socket counters include the collector's scrape connections. For the INT traces and metrics of `p4_dc_gateway`, see [In-band network telemetry](scenarios/programmable-sdn-p4.md#in-band-network-telemetry).

### Management network

Exporters reach the collector over a separate management network that routing protocols never advertise, so telemetry does not change the routes or traffic that agents diagnose. The collector has no data-plane interfaces, receives no injected failures, and appears in no packet captures. NIKA starts the collector and the exporters after it verifies the environment.

On Containerlab, a Linux host exports node metrics only when its topology entry sets an explicit management address, such as a `min3clos` client, or disables the default management network, such as a `dc_clos` rack host, which then gets its own link to the collector. Other Containerlab Linux nodes export no node metrics.

### Which devices export Prometheus metrics

NIKA collects Prometheus metrics only from devices an operator would monitor: its own infrastructure, not the machines of its users or customers. A device with role `host` is eligible only when it also declares the `node_metrics` capability; every other device is eligible. This rule does not affect flow records, PingMesh, or syslog.

| Device | Eligible | Reason |
| --- | --- | --- |
| Routers and switches, including OVS and BMv2 | yes | Operator infrastructure |
| Controllers: ONOS, the P4Runtime fabric manager, the Kubernetes control plane | yes | Operator control-plane servers |
| Web servers, load balancers, DNS, DHCP, Kubernetes workers | yes | Servers the operator manages |
| Rack hosts that declare `node_metrics` in `dc_clos`, `min3clos`, `sdn_l3_clos`, and `p4_dc_fabric` | yes | Servers in the operator's racks |
| User PCs, ISP customer hosts, external clients | no | Outside the operator's domain |
| INT collector of `p4_dc_gateway` | yes | Exports only `prometheus` metrics, which include its [INT metrics](../agents/mcp-servers.md#int-metrics) |
| Telemetry collector | no | Monitoring infrastructure, not a diagnosed device |

## Inspect and close an environment

Each environment runs as a session until you close it. Use `nika session inspect` to check a running session and `nika session close --session_id SESSION_ID` to remove it, rather than deleting runtime files or Docker objects by hand.

See the [failure reference](failures.md) for the faults matched to each environment and the [CLI reference](cli-reference.md) for all deployment options.
