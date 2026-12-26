# Campus and enterprise environments

Use these environments to test how an agent diagnoses faults in an organization's own network. `campus_lan` is a single routed campus with DHCP, DNS, and a load-balanced server farm. `enterprise_branch` is a multi-site WAN with a WireGuard and eBGP overlay over two providers and per-role VRFs.

```shell
uv run nika env run campus_lan -s s
uv run nika env run enterprise_branch -s s
```

Both environments run on Kathará at sizes `s`, `m`, and `l`. Close each one with `uv run nika session close --session_id SESSION_ID` when you finish. To run their routers on Cisco IOS XR or MikroTik RouterOS, see [ISP and vendor router environments](isp-wan-vendor.md#native-ios-xr-routers).

---

The sections below describe the topology, services, traffic, and verification of each environment.

## Campus LAN scenario

NIKA builds one campus LAN fabric: a three-router core triangle, distribution and access tiers, user LANs, and a server farm on core3. FRR advertises routed links and services through OSPF. Routed uplinks use `/31` networks from `172.16.0.0/16`; user LANs use `10.<core>.<distribution>.0/24`.

```text
user PCs -- access switches -- distribution routers
                                      \       /
                                  core triangle
                                        |
                              server-access device
                               /    |     |    \
                             DNS  HTTP  DHCP  load balancer
```

| Size | Distribution routers | Access switches | User hosts |
| --- | ---: | ---: | ---: |
| `s` | 2 | 2 | 2 |
| `m` | 4 | 8 | 16 |
| `l` | 8 | 32 | 128 |

Hosts acquire addresses from `dhcp_server`, and the distribution routers (`router_dist_*`) relay DHCP. The server farm sits behind `server_access_router`.

The farm adds an NGINX load balancer at `web99.local` and three backend web servers on `20.200.0.0/24`. Each `webN.local` server runs NGINX, which serves the campus software repository over HTTP and HTTPS and proxies other paths to the mock page service. Over HTTPS, `web0`-`web3.local` present one server certificate for their names and addresses, signed by the campus CA. Every PC trusts that CA.

Every PC browses `web0`-`web3.local` and `web99.local` every few tens of seconds. The teaching-lab PCs, which are every PC in the `10.2.<dist>.0/24` access blocks behind `router_core_2`, refresh their software catalog every few minutes by downloading the gzip-encoded `https://web0.local/packages/catalog.txt` (64 MiB decoded). Each PC also has a local archive job configured with one worker in `/etc/archive-job.json`.

Verification checks OSPF adjacency, cross-branch reachability, DNS, and HTTP.

## Enterprise Branch VPN scenario

`enterprise_branch` builds a multi-site enterprise WAN from one production template: HQ and a secondary DC hub (DC2), branch sites, and two provider underlays. Use it to diagnose underlay and overlay faults, VRF business isolation, hub-and-spoke VPN reachability, eBGP path preference with backup sessions, overlay-egress DSCP and QoS faults, and receiver-side TCP window bottlenecks on branch-to-HQ paths.

`campus_lan` is a single-campus L3 network, `dc_clos` is a data-center fabric, and the `isp_*` environments model carrier IGP and BGP. `enterprise_branch` adds an encrypted multi-site overlay with per-role VRFs.

Release `0.1.0` uses its own RIP mini-Internet environment, `rip_small_internet_vpn`. Run its tasks through the [release engine](../../benchmarks/benchmark-configuration.md#release-runs-and-retries).

### Sites, VRFs, and sizes

Every size keeps the two providers, the two hubs, WAN redundancy, and the WireGuard and eBGP overlay. Size scales the branch count and the hosts per LAN. Sizes `m` and `l` add an IOT VRF.

```text
  HQ CORP/SERVER/GUEST[/IOT] -- hq_edge ==WG+eBGP== brN_edge -- Branch CORP/GUEST[/IOT]
  DC2 CORP/SERVER/GUEST[/IOT] -- dc2_edge ==WG+eBGP== brN_edge
                               |                    |
                            isp1_core            isp2_core
  hq_edge ==WG+eBGP== dc2_edge   (hub interconnect, dual provider)
```

| Size | Hubs | Branches | Providers | VRFs (hub / branch) | Hosts per LAN | Overlay per branch |
| --- | ---: | ---: | ---: | --- | ---: | --- |
| `s` | HQ + DC2 | 2 | 2 | corp,server,guest / corp,guest | 1 | primary HQ (isp1) + backup HQ (isp2) + backup DC2 (isp1) |
| `m` | HQ + DC2 | 4 | 2 | + iot on all sites | 2 | same |
| `l` | HQ + DC2 | 8 | 2 | + iot on all sites | 4 | same |

Each site binds its business LANs into Linux VRFs on the Site Edge router (`vrf_corp`, `vrf_server`, `vrf_guest`, and on `m` and `l` also `vrf_iot`), so the Docker host needs the `vrf` kernel module; see [Host kernel lacks the vrf module](../troubleshooting.md#host-kernel-lacks-the-vrf-module-enterprise_branch). Each VRF table ends in an `unreachable` default route with the highest metric, so a lookup that matches no VRF route fails instead of falling through to the main table.

Sites do not mesh over physical links. Every Site Edge attaches to both providers, which carry only the underlay traffic between tunnel endpoints. WAN PE links, WireGuard tunnels, and eBGP sessions stay in the default VRF. SERVER keeps one host per hub as the HTTP anchor.

| Addressing | Value |
| --- | --- |
| Enterprise LANs | `10.<site_id>.<role>.0/24`, role octet `10` CORP, `20` SERVER, `30` IOT, `40` GUEST |
| Provider PE links | `100.64.0.0/16` |
| Tunnels | `172.30.0.0/16` |
| ASNs | HQ `65000`, branches `65001` upward, DC2 `65010` |

### Overlay routing

Site Edge routers terminate WireGuard site-to-site tunnels and run eBGP over them to exchange the authorized CORP and SERVER prefixes. FRR imports these overlay prefixes into the matching business VRFs. SERVER is a shared-services domain: CORP and SERVER exchange prefixes only through explicit route leaking. GUEST and IOT stay local, with a default route through the provider and NAT, and overlay BGP does not advertise them. Their isolation is a design property, not a fault.

Cross-site traffic follows `LAN VRF → Site Edge → VPN tunnel → Provider underlay → Remote Edge → Remote LAN VRF`. Branch-to-branch traffic hairpins through a hub. HQ and DC2 also peer directly over WireGuard and eBGP through both providers. Inbound local preference (200 primary, 100 backup) makes each branch's isp1 tunnel to HQ the active path, so branch traffic to DC2 also transits HQ. The isp2 tunnel to HQ and the direct tunnel to DC2 stay established as backups.

### Overlay QoS

Healthy Site Edges preserve DSCP on CORP overlay traffic and shape each WireGuard overlay egress with a two-class HTB queue. EF (DSCP 46) gets a reserved high-priority class. CS0 (best effort) is hard-capped at the rest of the link and served by `fq_codel`, as WAN-edge QoS pairs fair queueing and AQM with the default class (Cisco `fair-queue` in `class-default`, OpenWrt SQM `simple.qos`). Bulk transfers keep no standing queue and pings skip ahead of them, while a flow that sends above its fair share of the class is dropped.

| Size | Overlay egress capacity | EF reservation |
| --- | --- | --- |
| `s` | 8 Mbit/s | 4 Mbit/s |
| `m`, `l` | 16 Mbit/s | 7 Mbit/s |

Size `l` keeps the `m` rate because its eight branches share the same hubs and underlay.

### Internet breakout

GUEST and IOT LANs break out to the Internet locally. Each Site Edge source-NATs them to its own routed public address `198.18.<site_id>.10` on the primary WAN (br1 also holds `198.18.1.11`). The Linux server `internet_web`, on a LAN of `isp1_core` (`198.51.100.8/29`), hosts the public web service `198.51.100.10` on every device profile.

### Business traffic in `enterprise_branch`

The environment runs [business traffic](../network-scenarios.md#business-traffic) in every task:

| Traffic | Endpoints | Load |
| --- | --- | --- |
| File sync | `hq_srv:8080` (`filedist`, per-connection limit) to the first br1 CORP PC (`s`) or first two (`m`, `l`), one connection each, back to back; each transfer is logged to `/var/log/filesync.log` | `s` 2.4 / `m` 2.7 / `l` 2.7 Mbit/s per connection; br1 total `s` 2.4 / `m` 5.4 / `l` 5.4 Mbit/s, 60% of the 4 / 9 / 9 Mbit/s best-effort ceiling of `hq_edge` `wg_br1` |
| Calls (`softphone`, DSCP EF) | `hq_corp_pc` to the first CORP PC of every branch and DC2 | br1 video link `s` 3.85 / `m` 6.8 / `l` 6.8 Mbit/s each way, within the EF reservation; G.711 voice elsewhere. Each softphone logs per-call received packets, loss, and jitter every 10 s to `/var/log/softphone.log` |
| Guest Internet (`webclient`) | First GUEST host of every site to `198.51.100.10` through the NAT | 48 long-poll sessions, page loads of 32 parallel 2 to 12 KB fetches every 8 to 15 s, a 256 KB upload every 1 to 3 min |
| IoT telemetry (`iot-agent`, `m` and `l`) | First IOT host of every site to `198.51.100.10` through the NAT | 8 sessions posting every 10 s |

A [background traffic profile](../network-scenarios.md#background-traffic-profiles) shares the best-effort overlay class with this traffic. NIKA caps its load at 0.6 Mbit/s for size `s` and 1.35 Mbit/s for sizes `m` and `l` on FRR, and lower when a native router platform imposes a smaller cap. The 1 Mbit/s `uniform` baseline of generated tasks therefore runs at 0.6 Mbit/s on `s` and at 1 Mbit/s on `m` and `l`.

SERVER-role hosts serve static HTTP objects at `http://<server>/small.bin` (16 KB) and `http://<server>/large.bin` (1 MB, a few seconds over a healthy branch path), plus the 32 MB `projects.tar` that the br1 file sync pulls. Host containers run privileged, so the TCP receive-buffer sysctls (`net.ipv4.tcp_rmem`, `tcp_moderate_rcvbuf`) are writable for receiver-window faults. Docker usually keeps `net.core.rmem_max` read-only; the `tcp_rmem` maximum stays the effective TCP ceiling when it is below the host `rmem_max`.

### Underlay WAN propagation delay

Each attachment between a Site Edge and a provider applies a one-way `netem delay 20ms` on both PE ends. A path from a branch to HQ therefore sees about 40 ms one-way and about 80 ms RTT, plus WireGuard, with no added loss or jitter; branch-to-branch RTT is near 160 ms. The values come from the [Cisco Catalyst SD-WAN Small Branch Design Case Study](https://www.cisco.com/c/en/us/td/docs/solutions/CVD/SDWAN/cisco-sdwan-casestudy-smallbranch.html) (American GasCo):

| Case-study evidence | Value | Use in the environment |
| --- | --- | --- |
| Table 22 Bulk-Data SLA | 300 ms RTT ceiling | Healthy RTT stays well below it |
| Table 23 `SLA_BUSINESS_DATA` | 400 ms RTT, 2% loss, 100 ms jitter | Business-data AAR ceiling; BFD metrics are RTT |
| Table 22 Transactional-Data SLA | 50 ms RTT | Tighter interactive apps; bulk paths may exceed it |
| Table 6 Type 1 and 2 site bandwidth | up to 50 / 150 Mbps | Overlay `s`/`m`/`l` = 8 / 16 / 16 Mbit/s, scaled down |
| Geography | Atlanta HQ, stores in the southeastern US | Regional path from branch to DC |

The delay gives the WAN a realistic bandwidth-delay product. It is not part of any failure root cause.

### What verification checks

Verification covers:

- VRF devices on every edge
- every designed tunnel: underlay reachability, WireGuard, and BGP on both sides
- per-VRF RIB contents: CORP sees CORP plus the leaked SERVER prefixes; GUEST and IOT do not
- the hub interconnect
- every branch CORP to HQ CORP and DC2 CORP, plus HTTP to both hub SERVER hosts
- every branch pair through the CORP VRF overlay path
- every provider, which must carry no enterprise prefixes
- GUEST and IOT isolation from CORP
- every backup BGP session, with the primary path preferred
- HTB EF and best-effort classes on every WireGuard overlay egress
