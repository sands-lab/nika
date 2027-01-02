# Programmable SDN and P4 environments

Use these environments to test how an agent diagnoses faults in forwarding state that a controller programs, rather than state that distributed routing protocols compute. `sdn_l3_clos` runs ONOS and Open vSwitch over OpenFlow, and `p4_dc_fabric` and `p4_dc_gateway` run BMv2 switches under P4Runtime.

```shell
uv run nika env run sdn_l3_clos -s s
uv run nika env run p4_dc_fabric -s s
uv run nika env run p4_dc_gateway -s s
```

All three run on Kathará at sizes `s`, `m`, and `l`, and each keeps its controllers attached on an out-of-band network. NIKA builds the controller images it needs on the first deployment. Close each environment with `uv run nika session close --session_id SESSION_ID`.

---

The sections below describe the control plane, traffic, and verification of each environment.

## `sdn_l3_clos`

`sdn_l3_clos` is a symmetric leaf-spine L3 Clos under centralized ONOS control, with the [shared Clos dimensions and endpoint layout](clos-datacenter.md#shared-clos-design). Switches are Open vSwitch (`fail-mode=secure`, OpenFlow 1.3). The out-of-band control network is `172.31.0.0/16`, with ONOS at `172.31.0.100:6653`. Leaves share one virtual router MAC.

On deployment, NIKA starts the containers, waits until ONOS discovers the devices over live OpenFlow sessions, and then installs proactive IPv4 forwarding and OpenFlow `SELECT` ECMP groups (stable five-tuple hash) through the ONOS REST API, so the controller owns the forwarding state. The fabric has no STP and no `NORMAL` learning fallback. The `nika/onos` image runs on both amd64 and arm64 hosts.

Clients load pages and `small.bin` from the web servers every few seconds and download `large.bin` (16 MB) every few minutes.

Verification checks live OpenFlow sessions, topology consistency, addressing, cross-rack ICMP and HTTP, ECMP group shape, and the agreement between controller state and the OVS data plane. Agents inspect this environment with the [SDN diagnosis tools](../../agents/mcp-servers.md#sdn-kathara_sdn_mcp_server).

## P4 environments

Both P4 environments start BMv2 `simple_switch_grpc` with no local table file and configure forwarding through P4Runtime.

### `p4_dc_fabric`

`p4_dc_fabric` is a symmetric leaf-spine L3 Clos of BMv2 `simple_switch_grpc` switches under a NIKA P4Runtime fabric manager, with the [shared Clos dimensions and endpoint layout](clos-datacenter.md#shared-clos-design). The out-of-band control network is `172.31.0.0/16`, with `fabric_mgr` at `172.31.0.101`. Switches start without a P4 program and listen on port 9559. On deployment, NIKA compiles the v1model IPv4 fabric program once and then programs every switch with `SetForwardingPipelineConfig` and table and group writes.

A switch's role is table state: same-rack `/32` entries point to the host port, and remote `/24` entries use ActionSelector ECMP over all spines. Endpoints use `/32` addresses on rack `10.0.<leaf>.0/24`, send all IPv4 traffic through gateway `.1`, and keep a permanent neighbor entry for the shared virtual router MAC.

Clients load pages and `small.bin` from the web servers and download `large.bin` (2 MB) every few minutes. `web_2` runs a search front end that about once a second queries up to four index shards on other web servers (UDP 11311), which all answer at once with 24 datagrams of 1400 bytes.

Verification checks `simple_switch_grpc`, out-of-band reachability, P4Runtime reads against the intended state, same-rack and sparse cross-rack ICMP, HTTP to a remote web server, and multi-flow ECMP counters on at least two spines. Agents inspect the switches with the [BMv2 diagnosis tools](../../agents/mcp-servers.md#p4--bmv2-kathara_bmv2_mcp_server).

Release `0.1.0` uses its own Layer 2 counter environment, `p4_counter`. Run its tasks through the [release engine](../../benchmarks/benchmark-configuration.md#release-runs-and-retries).

### `p4_dc_gateway`

`p4_dc_gateway` connects one external client to each gateway, fully meshes gateways to spines and spines to leaves, and connects two HTTP services to each leaf. Every switch also joins a telemetry LAN, and an isolated out-of-band network carries P4Runtime traffic.

| Size | Gateways | Spines | Leaves | External clients | HTTP services |
| --- | ---: | ---: | ---: | ---: | ---: |
| `s` | 2 | 2 | 2 | 2 | 4 |
| `m` | 4 | 4 | 4 | 4 | 8 |
| `l` | 8 | 8 | 8 | 8 | 16 |

The shared v1model pipeline provides IPv4 LPM, five-tuple ActionSelector ECMP, packet and byte counters, INT-MD source, transit, and sink processing, four-position SYN and non-SYN counting Bloom filters, per-port ECN thresholds, and queue occupancy.

```shell
uv run nika env run p4_dc_gateway -s s
uv run nika traffic run burst --sources client_1,client_2 --destination service_1_1 --protocol tcp --rate 10M --packet-size 1200 --duration 10 --seed 42
```

#### In-band network telemetry

Release `0.3.0` and sessions that run the installed NIKA code use [INT-MD](../../../GLOSSARY.md#int-md) as described here; release `0.2.0` runs [INT-MX](../../../GLOSSARY.md#int-mx), see [Release `0.2.0` queries](../../agents/mcp-servers.md#release-020-queries). Gateways are the INT sources and add INT to packets toward the service range, gateways and spines are transit hops, and leaves are the sinks. INT-MD follows the header, instruction bitmap, metadata stack, and M and E flag rules of the [INT Dataplane Specification 2.1](https://github.com/p4lang/p4-applications/blob/master/docs/INT_v2_1.pdf), with these differences:

- INT follows the IPv4 header and is marked by the experimental IPv4 protocol number 253 instead of the specification's INT over TCP/UDP indicators. Its shim has the layout of the INT over TCP/UDP shim with next-protocol type (NPT) 2, which carries the original IP protocol number, so INT changes no TCP or UDP checksum.
- The leaf exports each packet's metadata stack as JSON over UDP to the INT collector instead of a Telemetry Report.
- Instruction bits 0 to 8 are supported. BMv2 has no transmit utilization or shared buffer, so bits 7 and 8 report the all-ones invalid value, and bits 9 to 15 add nothing.
- Queue occupancy is the depth of the modeled virtual queue below, and hop latency is the BMv2 ingress-to-egress interval in nanoseconds at microsecond resolution.

Agents query the packet traces with [`int_query_telemetry`](../../agents/mcp-servers.md#telemetry-kathara_telemetry_mcp_server). With `prometheus` [telemetry](../network-scenarios.md#telemetry), the INT collector also exports [INT metrics](../../agents/mcp-servers.md#int-metrics) that summarize the traces per switch port and per leaf, alongside its own node metrics.

#### Queues and ECN

Each BMv2 egress port models congestion with a virtual queue capped at 64 packets that drains at about 61 packets per second. With a positive ECN threshold, the switch changes either ECN-Capable Transport (ECT) codepoint, ECT(0) or ECT(1), to Congestion Experienced (CE) when the virtual queue depth reaches or exceeds that threshold. A threshold of zero disables marking on the port. The virtual queue itself never drops packets. See the [INT-MD query examples](../../agents/mcp-servers.md#telemetry-kathara_telemetry_mcp_server) to interpret packet traces and per-port summaries.

#### Stateful load balancer

Each gateway serves the TCP VIP `20.0.0.1:80` as a SilkRoad-style stateful L4 load balancer. A versioned 64-bucket DIP pool picks a backend for a new connection. A gateway-local agent learns the connection about 5 ms after its SYN by pinning the five-tuple to that DIP in the 256-entry `lb_conn_table`; RST, FIN, and idleness remove the entry. The agent reads its learning delay and connection limit (`max_connections`, 256) from `/etc/lb-agent/config.json`. A connection it cannot pin because the table is full stays mapped by the pool hash alone.

The two backends of the VIP (`service_1_1`, `service_1_2`) are meant to be reached through `20.0.0.1:80`. The gateway rewrites the source of a reply to the VIP only for connections it translated, so a client that connects to a backend address directly talks to an ordinary host.

The agent also performs a routine pool update (a VIP version flip, as during deploys or scaling) on every gateway every 60 to 180 seconds, after waiting up to 100 ms for pending connections to be learned. Learned connections keep their DIP across the update. The agent logs each update, a full table, and any reset of a connection it has not learned in `/tmp/lb-agent.log` on the gateway.

#### Paths and traffic

External clients reach their gateway over a provider access circuit with a 1400-byte path MTU (the gateway's `egress_mtu` entry for the client port). For a larger packet with DF set toward a client, the gateway returns ICMP Fragmentation Needed to the sender, so services rely on path MTU discovery for large downloads. The fabric carries only north-south traffic: gateways and leaves carry routes for clients and for services, so client-to-client and cross-leaf service-to-service pairs have no path by design.

Users at each client site keep keep-alive browsing sessions to the VIP (some reopen every 10 to 30 seconds), load `small.bin` from the services directly, and download `large.bin` (2 MB) through the VIP or from a service every few minutes. `service_1_1` runs a status collector that every few seconds polls the agent at every client site (UDP 11311), and all sites answer at once with 24 datagrams of 1400 bytes.

The fabric controller logs every P4Runtime Write it sends, with the status of each update, in `/var/log/p4rt/controller.log` on `fabric_mgr`. See the [BMv2 diagnosis tools](../../agents/mcp-servers.md#p4--bmv2-kathara_bmv2_mcp_server) to inspect the programmed switch state.
