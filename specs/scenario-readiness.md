---
scope:
  - src/nika/net_env/*/verify.py
  - src/nika/net_env/isp/**
  - src/nika/net_env/frr_validation.py
tests:
  - tests/nika/net_env/test_validation_contract.py
  - tests/nika/net_env/test_kathara_verify.py
  - tests/nika/net_env/test_clab_min3clos_verify.py
  - tests/nika/net_env/test_k8s_lab_verify.py
  - tests/nika/net_env/test_scenario_e2e.py
status: implemented
---

# Scenario readiness checks

Each row below defines a required runtime check or generated family of checks for one scenario in the [scenario coverage](scenario-validation.md#scenario-coverage) table. NIKA accepts a scenario only when every required check passes. The [two-layer healthy baseline](scenario-validation.md#two-layer-healthy-baseline) defines when readiness and full verification run.

## `dc_clos`

Readiness verifies every declared node, planned eBGP peer, and client address; full verification adds DNS and named HTTP delivery from every client, using native router queries for mixed IOS XR or RouterOS profiles ([Data-center Clos](../docs/operations/scenarios/clos-datacenter.md#shared-clos-design)).

| Target | Measurement | Expected result |
| --- | --- | --- |
| Every declared node | Compare expected names with `runtime.list_nodes()` | Every node is deployed |
| Every router and planned peer | Parse the router's BGP summary | Every planned peer is established |
| Every client | Inspect `eth0` IPv4 address | Declared rack address is present |
| Every client to declared DNS servers | Ping and query declared service names | Reply and expected DNS answer |
| Every client to named web services | Request URLs such as `http://web-2.fabric` | HTTP `200` |

## `campus_lan`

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

## `enterprise_branch`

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

## `sdn_l3_clos`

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

## `p4_dc_fabric`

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

## `p4_dc_gateway`

Programmable gateway-spine-leaf service fabric with P4Runtime control plane and INT-MD telemetry collector.

| Target | Measurement | Expected result |
| --- | --- | --- |
| Gateways, spines, leaves, endpoints, `fabric_mgr`, `collector` | Compare expected names with deployed nodes | Every expected node exists |
| Every modeled fabric switch | `simple_switch_grpc` process check | Running on every switch |
| Fabric manager and switches | P4Runtime manager `read` | Returns every modeled switch, pipeline ready, zero mismatch, non-empty LPM/groups/members |
| Every modeled client and Web URL | HTTP request | HTTP `200` |
| `collector` | `python3` process check | Running |
| First client to first HTTP service own address (non-VIP) and `collector` | TCP/80 connection then read `/var/lib/int-collector/int_reports.jsonl` | Matching record with flow/packet IDs, positive timestamp, `trace_complete=true`, at least 3 hops covering gateway/spine/leaf, each with switch name/ID, ingress/egress ports, latency, and queue occupancy |

## `isp_<topology>`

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

## `min3clos`

Five-node SR Linux or SONiC eBGP Clos connecting two clients.

| Target | Measurement | Expected result |
| --- | --- | --- |
| `leaf1`, `leaf2`, `spine1`, `client1`, `client2` | Compare expected names with deployed nodes | Every node exists |
| Expected leaf and client interfaces | Read interface operstate | Every checked interface is `up` |
| `leaf1`, `leaf2` | Parse BGP neighbors | Required neighbors established |
| `client1`, `client2` | Ping default gateways and each other | All probes reply |

## `k8s_lab`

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

## `llmd_lab`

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
