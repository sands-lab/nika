# ISP backbone and vendor router environments

Use the ISP environments to test how an agent diagnoses IGP and BGP faults on carrier backbones built from published topologies. Use the vendor router profiles to run these and other environments on Cisco IOS XR, MikroTik RouterOS, Nokia SR Linux, or SONiC instead of FRR; [Multi-vendor routers](../multi-vendor-routers.md) compares what each platform supports.

```shell
uv run nika env run isp_abilene
uv run nika session close --session_id SESSION_ID
```

Each ISP topology is its own environment ID, such as `isp_abilene`, and takes no size. Run `uv run nika env list` to see every topology and its backends.

---

The sections below describe the ISP topologies and options first, then the setup and behavior of each vendor router platform.

## SNDlib ISP scenarios

NIKA imports [SNDlib](https://sndlib.put.poznan.pl/networks.overview.action) graphs. It converts each SNDlib node into a router, each physical link into a point-to-point `/31`, and each router into an attachment point for a `pc_<router>` traffic host. Kathará renders the routers as FRR by default. Containerlab renders the same plan as Nokia SR Linux or SONiC routers. SNDlib supplies the topology, link attributes, and demand matrices; NIKA supplies the IGP and optional BGP presets.

The working benchmark puts a Containerlab platform on the graphs whose routers, with one traffic host each, fit the memory of 11 SR Linux routers: graphs of up to 11 routers on SR Linux and up to 55 on SONiC. `nika env run` does not apply that cap.

Abilene is one example. The map shows its 12 routers and 15 links; NIKA also attaches a `pc_<router>` traffic host to each router.

<img src="../../../assets/images/abilene-sndlib-topology.svg" alt="Abilene SNDlib backbone with 12 routers and 15 links across the United States" width="800">

Map: [TopoHub's Abilene topology](https://www.topohub.org/?topology=sndlib%2Fabilene), based on [SNDlib](https://sndlib.put.poznan.pl/networks.overview.action). © Piotr Jurkiewicz; [MIT license](../../../assets/images/abilene-sndlib-topology.LICENSE). The topology matches the vendored [`abilene.xml`](../../../src/nika/topology/data/abilene.xml).

Without options, an ISP environment runs on Kathará with FRR, IS-IS, a constant metric of 10, and no BGP. These examples select other protocols and platforms:

```shell
uv run nika env run isp_abilene --igp ospf --metric-strategy routing_cost --bgp-mode ibgp_rr
uv run nika env run isp_france --backend containerlab --device-profile nokia_srlinux --igp isis
uv run nika env run isp_abilene --backend containerlab --device-profile sonic --bgp-mode ebgp
uv run nika env run isp_abilene --device-profile routeros --igp isis
```

| Option | Accepted values | Default | Effect |
| --- | --- | --- | --- |
| `--backend` | `kathara`, `containerlab` | `kathara` | Selects the Kathará or Containerlab deployment |
| `--device-profile` | `frr`, `nokia_srlinux`, `sonic`, `iosxr`, `routeros` | Derived from the backend | Router platform. `nokia_srlinux` and `sonic` run on Containerlab; see [SONiC routers](#sonic-routers-on-containerlab). `iosxr` and `routeros` run on Kathará and need their images; see [native IOS XR routers](#native-ios-xr-routers) and [RouterOS routers](#run-other-environments-on-routeros-routers) |
| `--igp` | `isis`, `ospf` | `isis` | Selects the IGP |
| `--metric-strategy` | `constant`, `routing_cost`, `inv_capacity` | `constant` | Maps SNDlib link data to IGP metrics |
| `--constant-metric` | Positive integer | `10` | Sets constant and fallback metrics |
| `--bgp-mode` | `none`, `ibgp_rr`, `ebgp` | `none` | Adds a NIKA-defined BGP preset |

### BGP presets

`ibgp_rr` uses AS 65000, selects up to two route reflectors, and originates up to three TEST-NET business prefixes. Originators hold these prefixes on a `lo1` dummy interface that no IGP runs on, so only BGP carries them.

`ebgp` partitions the physical graph into up to three connected AS regions. Each AS uses one route reflector, and each physical AS boundary carries an eBGP session. The IGP forms adjacencies inside each AS and treats inter-AS interfaces as passive. ASes exchange only the originated business prefixes, so each `pc_<router>` subnet is internal to its AS: traffic hosts reach traffic hosts in their own AS, not in other ASes.

### Business traffic in ISP environments

Every ISP environment runs [business traffic](../network-scenarios.md#business-traffic) that follows the topology's SNDlib demand matrix:

- **Data-set syncs.** Each `pc_<router>` host publishes an 8 MB data set over HTTP on port 8080 and repeatedly syncs the data set of the PoP it has the largest demand from. A PoP that no host pulls from is synced by its own largest-demand destination. Each transfer is paced at 0.3 to 2.5 Mbit/s, scaled from its demand. In `ebgp` mode the pairs stay inside one AS.
- **Sessions.** Each business prefix hosts a web and push service, and the three hosts that send that PoP the most demand keep persistent sessions and page loads to it. On Kathará FRR the service listens on the originator's prefix `.1`; on Containerlab and other platforms that cannot run the service on the router, it listens on that originator's traffic host. Without BGP, the busiest PoP's traffic host runs the service instead.

In `isp_abilene`, `atlam5` reaches `atlang` over a GRE tunnel whose IP MTU is 1476 on both ends, so full-size TCP across that link relies on Path MTU Discovery.

### Named ISP specials

Environments with complex overlays have fixed IDs and run on Kathará with FRR only:

| Environment | Topology | Profile |
| --- | --- | --- |
| `isp_abilene_ebgp_rpki` | Abilene | OSPF + eBGP + offline RPKI/ROV |
| `isp_geant_ebgp_rpki` | GEANT | OSPF + eBGP + offline RPKI/ROV |
| `isp_abilene_ebgp_rtbh` | Abilene | OSPF + eBGP + RTBH blackhole |
| `isp_dfn-bwin_ebgp_rtbh` | DFN-BWIN | OSPF + eBGP + RTBH blackhole |

```shell
uv run nika env run isp_abilene_ebgp_rpki
uv run nika env run isp_dfn-bwin_ebgp_rtbh
```

In the RPKI specials, AS65001 originates `203.0.113.0/24` and `203.0.114.0/24` under matching ROAs. AS65002 also routes both prefixes inside its network to an on-net cache and keeps them out of eBGP with an export-deny prefix list. One AS65003 border router validates received routes against an offline Routinator cache.

### SNDlib topologies

NIKA ranks the 26 vendored SNDlib graphs by node count, breaks ties by topology name, and divides the ordered catalog into fixed tiers of 8, 9, and 9 graphs. The tier is the environment's `s`, `m`, or `l` size, which benchmark sampling uses; it is not a command-line option. Representative graphs: `isp_abilene` (`s`, 12 nodes), `isp_france` (`m`, 25 nodes), `isp_pioro40` (`l`, 40 nodes).

| Topology | Nodes | Links | Demands | Topology | Nodes | Links | Demands |
| --- | ---: | ---: | ---: | --- | ---: | ---: | ---: |
| `abilene` | 12 | 15 | 132 | `atlanta` | 15 | 22 | 210 |
| `brain` | 161 | 332 | 14,311 | `cost266` | 37 | 57 | 1,332 |
| `dfn-bwin` | 10 | 45 | 90 | `dfn-gwin` | 11 | 47 | 110 |
| `di-yuan` | 11 | 42 | 22 | `france` | 25 | 45 | 300 |
| `geant` | 22 | 36 | 462 | `germany50` | 50 | 88 | 662 |
| `giul39` | 39 | 172 | 1,471 | `india35` | 35 | 80 | 595 |
| `janos-us` | 26 | 84 | 650 | `janos-us-ca` | 39 | 122 | 1,482 |
| `newyork` | 16 | 49 | 240 | `nobel-eu` | 28 | 41 | 378 |
| `nobel-germany` | 17 | 26 | 121 | `nobel-us` | 14 | 21 | 91 |
| `norway` | 27 | 51 | 702 | `pdh` | 11 | 34 | 24 |
| `pioro40` | 40 | 89 | 780 | `polska` | 12 | 18 | 66 |
| `sun` | 27 | 102 | 67 | `ta1` | 24 | 55 | 396 |
| `ta2` | 65 | 108 | 1,869 | `zib54` | 54 | 81 | 1,501 |

Cite [SNDlib](https://sndlib.put.poznan.pl/home.action) when you publish results that use these topologies.

### Replay the demand matrix

To load the backbone with the full demand matrix, or a cached dynamic series, on top of the business traffic, replay it with iperf after deployment:

```shell
uv run nika traffic run matrix-replay --mode demands --unit K --max-intervals 1 --background
```

SNDlib traffic values keep their source units. `--unit` tells iperf how to interpret them; NIKA does not treat them as Mbit/s by default.

## Topology Zoo ISP scenarios

NIKA also vendors 259 graphs from the [Internet Topology Zoo](http://www.topology-zoo.org/) as `isp_<name>` environments, for example `isp_geant2012`, `isp_cogentco`, or `isp_garr201201`. Zoo Abilene is skipped because `isp_abilene` already comes from SNDlib, and KDL (754 routers) is skipped because it is too large for one host.

```shell
uv run nika env run isp_geant2012 --igp ospf --bgp-mode ebgp
```

Zoo environments use the same IGP and BGP options, traffic hosts, and compatible failures as the SNDlib environments, with these differences:

- They run on Kathará: FRR by default, or native routers with `--device-profile iosxr` or `--device-profile routeros`.
- Topology Zoo has no demand matrix, so `nika traffic run matrix-replay` rejects them.
- They are excluded from benchmark generation. The `s`, `m`, or `l` size is metadata only: 15 or fewer routers is `s`, 28 or fewer is `m`, and more is `l`.
- The importer adapts each graph:
  - It keeps only the largest connected component and drops self-loops, so every router can reach every other router.
  - Router names are ASCII slugs of the zoo labels, at most 19 characters, with `_2`, `_3` suffixes for duplicates.
  - Parallel zoo edges become parallel links. A link-level failure on one member of a parallel bundle can be masked by ECMP over the others.
  - `LinkSpeedRaw` becomes link capacity in Mbit/s, which `--metric-strategy inv_capacity` uses. With that strategy, 28 zoo graphs have parallel links with unequal metrics. OSPF keeps each member's metric and forwards over the cheapest one. FRR IS-IS costs a neighbor by its cheapest adjacency but can forward over any of them, so with `--igp isis` every member of a parallel bundle gets the bundle's lowest metric and the bundle forwards as ECMP. Use `--igp ospf` when per-member capacity metrics matter.

Sizes range from 4 to 197 routers (`isp_cogentco`), and every router also gets a traffic host, so the largest environments run about 400 containers. Cite the Topology Zoo paper (Knight et al., IEEE JSAC 2011) when you publish results that use these topologies.

## IOS XR simple BGP scenario

`iosxr_simple_bgp` connects two Cisco XRd Control Plane routers over eBGP, each with one Linux PC. The PCs run the same [business traffic](../network-scenarios.md#business-traffic) as [`min3clos`](clos-datacenter.md#min3clos) across both routers. Cisco licensing does not allow NIKA to redistribute or build the XRd image, so you load and tag it before deployment.

Give the host at least 8 vCPUs and 16 GB of RAM. On a host with 4 vCPUs and 8 GB, one of the two routers crashes during boot (`Bus error` in `/var/log/startup.log` inside the container) and the environment never passes startup verification.

### Install the XRd image

Cisco publishes no public download URL. If you have the tarball, the installer loads and tags it in one step:

```shell
./scripts/install.sh --with-vendor-images --xrd-tarball /path/to/xrd-control-plane-container-x86_64-<version>.tgz
```

You can also place the file at `.nika_cache/vendor/xrd-*.tgz` and run `./scripts/install.sh --with-vendor-images`. To install the image by hand:

1. Download the XRd Control Plane container tarball from Cisco with a CCO account that has an XRd Control Plane entitlement, for example through Cisco Software Download or Cisco Modeling Labs. The file looks like `xrd-control-plane-container-x86_64-<version>.tgz`.
2. Load the image and tag it as `ios-xr/xrd-control-plane:26.2.1`, the reference NIKA deploys. The Cisco download wraps the image with signing files, so extract the inner `*.dockerv1.tgz` first. Tag a different XRd version with the same reference.

   ```shell
   tar -xzf xrd-control-plane-container-x86_64-<version>.tgz --wildcards '*.dockerv1.tgz'
   docker load -i xrd-control-plane-container-x64.dockerv1.tgz
   docker tag <loaded-repo>:<loaded-tag> ios-xr/xrd-control-plane:26.2.1
   docker images | grep xrd-control-plane
   ```

3. Raise the host inotify limits for XRd (IOS XR 7.9.2 or later); follow [Host inotify limits too low](../troubleshooting.md#host-inotify-limits-too-low-k3s--xrd).
4. Deploy the environment:

   ```shell
   uv run nika env run iosxr_simple_bgp
   ```

If the tag is missing, `nika env run iosxr_simple_bgp` stops with an error that lists the same `docker load` and `docker tag` steps instead of deploying a broken environment.

Each router runs privileged with IPv6 enabled. XRd zero-touch provisioning can briefly race the container network namespace at first boot. The router startup scripts retry the configuration until it applies, so a slow first boot is expected.

## Native IOS XR routers

To study the same routing design on Cisco IOS XR, pass `--device-profile iosxr`. NIKA keeps the environment's topology, addressing, hosts, and services, and runs the routers of the eligible roles as XRd Control Plane containers with native IOS XR configuration. Nodes in other roles keep their FRR or Linux design, so tasks and ground truth are unchanged. Readiness and verification read XR's own `show` output on the XR routers.

```shell
uv run nika env run isp_arpanet196912 --device-profile iosxr --igp isis --bgp-mode ibgp_rr
uv run nika env run dc_clos -s s --device-profile iosxr
uv run nika env run campus_lan -s s --device-profile iosxr
uv run nika env run enterprise_branch -s s --device-profile iosxr
```

| Environment | Routers on IOS XR | Routing on IOS XR | Sizes |
| --- | --- | --- | --- |
| `isp_<topology>` (SNDlib and Topology Zoo) | All | OSPF or Level-2 IS-IS; BGP `none`, `ibgp_rr`, or `ebgp` with the business-prefix allow-list | Graphs that pass memory admission |
| `dc_clos` | Spines; FRR keeps the bridged leaves | eBGP with multipath across spines | `s` |
| `campus_lan` | Core routers | Multi-area OSPF with the FRR distribution and server gateways | `s`, `m`, `l` |
| `enterprise_branch` | Provider routers | Static underlay routes with the provider WAN delay | `s`, `m`, `l` |

Campus distribution and server gateways stay FRR because they bridge access ports into a routed interface and relay DHCP, and XRd Control Plane cannot route a bridged interface. Enterprise site edges stay FRR because they terminate WireGuard, VRFs, and NAT, which XRd does not provide. The RPKI and RTBH ISP specials remain FRR only.

Each XRd router uses about 2 GiB of memory and has a 3 GiB limit, so NIKA checks available memory before it creates any container and rejects larger `dc_clos` sizes. Install the image and raise the inotify limits as described for [`iosxr_simple_bgp`](#install-the-xrd-image). XR boots and applies its configuration in three to five minutes, which the readiness check waits for.

The XRd image has no `tc`. XR traffic still passes the queueing disciplines of the container interfaces, so NIKA applies the enterprise provider WAN delay from a short-lived helper container in the router's network namespace. For [link and interface failures](../failures.md#link--interface), NIKA applies capacity limits and packet corruption on the Docker host.

XRd does not observe the carrier state of its Linux interfaces. After `link_down`, `show interfaces` in XR still reports the port as up; the IGP or BGP session fails when its hold time expires (40 seconds for OSPF, 30 seconds for IS-IS, 180 seconds for BGP). Use `ip link` in the router container to see the carrier state.

## RouterOS simple BGP scenario

`routeros_simple_bgp` connects two MikroTik RouterOS Cloud Hosted Router (CHR) routers over eBGP, each with one Linux PC. The PCs run the [business traffic](../network-scenarios.md#business-traffic) of `min3clos` across both routers, scaled to the [RouterOS send cap](#run-other-environments-on-routeros-routers) (600 and 300 kbit/s of replication). Each RouterOS router boots a full QEMU VM inside its container through vrnetlab, unlike XRd, which runs as a native container process. MikroTik licensing does not allow NIKA to redistribute a prebuilt RouterOS container image, so you build `vrnetlab/mikrotik_routeros:7.21.5` locally before deployment with `./scripts/install.sh --with-vendor-images` (or by hand as an alternative).

Boot is slower than in the FRR and XRd environments because each router boots a nested VM. The verification window accounts for this, so a slow first boot is expected and not a failure.

### Install the RouterOS image

RouterOS needs KVM on the Docker host: `/dev/kvm` must exist, and if the host is itself a VM, the hypervisor must enable nested virtualization. Without KVM, boot is much slower or does not complete.

The installer downloads CHR from MikroTik, clones `hellt/vrnetlab` into `.nika_cache/vendor/vrnetlab`, builds the image, and tags it as `vrnetlab/mikrotik_routeros:7.21.5`. Set `NIKA_VENDOR_CACHE` to use another cache root. If the image already exists locally, the installer skips the download and build.

```shell
./scripts/install.sh --with-vendor-images
uv run nika env run routeros_simple_bgp
```

If the tag is missing, `nika env run routeros_simple_bgp` stops with an error that points at `./scripts/install.sh --with-vendor-images` instead of deploying a broken environment.

To build the image by hand with the same cache layout:

1. Download a CHR image from [mikrotik.com/download](https://mikrotik.com/download) that matches the Docker host architecture: the `.vmdk` variant for x86, or `.vdi` for arm64. Direct links for 7.21.5: `https://download.mikrotik.com/routeros/7.21.5/chr-7.21.5.vmdk.zip` (amd64) and `https://download.mikrotik.com/routeros/7.21.5/chr-7.21.5-arm64.vdi.zip` (arm64).
2. Unzip the CHR image, clone `hellt/vrnetlab` into the vendor cache, copy the image into `mikrotik/routeros`, and build it. The vrnetlab base image already ships `sshpass`, which NIKA uses to reach the RouterOS management API. Do not change the image's `ENTRYPOINT` or `--connection-mode`: NIKA passes `--connection-mode macvtap` at deploy time, because Kathará attaches interfaces before the container starts.

   ```shell
   mkdir -p .nika_cache/vendor
   git clone --depth 1 https://github.com/hellt/vrnetlab .nika_cache/vendor/vrnetlab
   # copy the unzipped CHR .vmdk or .vdi into .nika_cache/vendor/vrnetlab/mikrotik/routeros
   cd .nika_cache/vendor/vrnetlab/mikrotik/routeros
   make docker-image
   ```

3. Tag the built image as `vrnetlab/mikrotik_routeros:7.21.5`, the reference NIKA deploys. Tag a different RouterOS version with the same reference.

   ```shell
   docker tag <built-tag> vrnetlab/mikrotik_routeros:7.21.5
   docker images | grep routeros
   ```

## Run other environments on RouterOS routers

To study the same routing design on MikroTik RouterOS, pass `--device-profile routeros`. First [install the RouterOS image](#install-the-routeros-image). As with [native IOS XR routers](#native-ios-xr-routers), NIKA keeps the environment's topology, addressing, hosts, and services, and runs the routers of the eligible roles as RouterOS VMs with native configuration. Their container interfaces keep their names, so tasks and ground truth are unchanged.

```shell
uv run nika env run isp_arpanet196912 --device-profile routeros --igp isis --bgp-mode ibgp_rr
uv run nika env run dc_clos -s s --device-profile routeros
uv run nika env run campus_lan -s s --device-profile routeros
uv run nika env run enterprise_branch -s s --device-profile routeros
```

| Environment | Routers on RouterOS | Routing on RouterOS | Sizes |
| --- | --- | --- | --- |
| `isp_<topology>` (SNDlib and Topology Zoo) | All | OSPF or Level-2 IS-IS; BGP `none`, `ibgp_rr`, or `ebgp` with the business-prefix allow-list | Graphs that pass memory admission |
| `dc_clos` | All | eBGP with one best path per prefix | `s` |
| `campus_lan` | Core, distribution, and server gateways | Multi-area OSPF, bridged gateways, and DHCP relay | `s` |
| `enterprise_branch` | Site edges | Per-role VRFs, WireGuard, overlay eBGP, guest NAT, and EF/BE overlay QoS | `s` |

Each router is a VM that needs about 1 GiB, so NIKA checks available memory before it creates any container. A router supports at most 30 data ports. The RPKI and RTBH ISP specials remain FRR only.

Agents run RouterOS commands with the `routeros_exec` tool of [`kathara_routeros_mcp_server`](../../agents/mcp-servers.md#use-dedicated-diagnosis-tools). RouterOS `ether1` is vrnetlab's management port. In an ISP environment, container interface `ethN` is RouterOS `ether(N+1)`; in the other environments, `ethN` is `ether(N+2)`. If RouterOS rejects a startup command, the environment fails immediately with the router name and the RouterOS import error instead of waiting for the verification deadline.

### Traffic limits on RouterOS

The CHR image runs with the free license, which sends at most 1 Mbit/s on each interface. NIKA sizes traffic that crosses RouterOS routers below that cap: paced business transfers use at most 60% of it and a [background traffic profile](../network-scenarios.md#background-traffic-profiles) at most 15%, which leaves headroom for hub edges that carry several tunnels on one port. In `enterprise_branch`, the overlay QoS shrinks by the same factor as the sync and video it carries (600 kbit/s with a 300 kbit/s EF reservation at size `s`), so the QoS behaves as it does on FRR. Downloads, such as the `campus_lan` catalog, keep their size and are read at a limited rate, so they take longer.

Paths that carry less than 1.5 Mbit/s of bulk traffic are not targets of failures that need `bulk_transit` traffic. Failures that need a faster path, such as `receiver_resource_contention` and `link_packet_corruption`, have no RouterOS tasks.

### How RouterOS differs from FRR

- RouterOS installs one best BGP path, so `dc_clos` traffic uses a single spine instead of FRR's equal-cost multipath.
- RouterOS advertises passive IS-IS interfaces, such as host-facing links, with metric 0. Route selection is unchanged because each such prefix has one origin.
- On a RouterOS site edge, the WAN stays in `main`, and the WireGuard tunnels and their eBGP sessions run in an `overlay` VRF. BGP VPN route targets leak overlay routes into `vrf_corp` and `vrf_server` and export their LANs back. This matches the FRR edge, where each business VRF imports the default VRF's BGP routes and the other business VRFs' local LANs, and guest VRFs import nothing. Overlay QoS uses mangle packet marks and a queue tree with the same EF and BE rates as the FRR edge's HTB classes. The WAN delay stays on the container links.

Link-down failures behave as on FRR. QEMU does not pass a container interface's link state to the VM, so a watcher in each router container mirrors it to the RouterOS port, and routes over a downed link are withdrawn at once. The watcher also treats an interface that `link_detach` moved out of the container as down.

Link-quality failures, such as `link_capacity_bottleneck`, are not supported on a link between two RouterOS routers and raise `RuntimeCapabilityError`. Target a link with at least one FRR or Linux endpoint instead.

Failures that change router state apply the same root cause with RouterOS commands: WireGuard keys and allowed addresses, DSCP remarking, source NAT, BGP filters, AS numbers, advertisements and hijacks, blackhole routes, interface MTU, and ICMP filters. `routing_service_down` is rejected on RouterOS routers, which expose no persistent routing-service stop operation.

## SONiC routers on Containerlab

To deploy a Containerlab environment on SONiC routers, pass `--device-profile sonic`. The SONiC virtual switch needs a Docker host that can run `linux/amd64` containers; on arm64 hosts, enable amd64 emulation before deployment.

```shell
uv run nika env run min3clos --device-profile sonic
uv run nika env run isp_abilene --backend containerlab --device-profile sonic
```

A native deployment fetches a missing SONiC image automatically from a digest-pinned mirror in GitHub Container Registry. To avoid that pull during deployment, run `uv run nika images prepare` in advance; it prepares the runtime images and caches, including SONiC. Firecracker trials copy the local image into the guest base, so on an already configured Firecracker host, run `uv run nika images prepare` on the host if the SONiC image is missing. For new installations, see [Firecracker host setup](../firecracker.md#set-up-the-host-once).

See [Firecracker VM sizing](../firecracker.md#vm-size) for memory budgets and [scenario startup performance](../../benchmarks/scenario_perf.md#sonic-containerlab) for measured deployment time and memory.

SONiC routes with FRR. NIKA writes ports and addresses to CONFIG_DB and the routing protocols to FRR, and SONiC programs FRR's routes into APPL_DB through FPM, as on a hardware switch. Container interface `eth<k>` is SONiC port `Ethernet<4(k-1)>`, and topology links name the container interface. Inside a router, `show` commands, `vtysh`, `redis-cli`, and the Linux tools work as on SONiC. Agents run SONiC CLI commands with the `sonic_exec_cli` tool of [`containerlab_sonic_mcp_server`](../../agents/mcp-servers.md#use-dedicated-diagnosis-tools).

| Environment | Startup verification | Added by full verification |
| --- | --- | --- |
| ISP | SONiC services, routing adjacencies, and loopback reachability; with BGP, also BGP sessions and prefix propagation | CONFIG_DB addresses in the kernel, FRR routes in APPL_DB, traffic-host reachability, and shortest-path forwarding |
| `min3clos` | Deployed nodes, client addresses, BGP sessions, and router loopback reachability | Client gateway and cross-leaf client reachability over IPv4 and IPv6 |

Full verification runs when `nika.runtime_validation.depth` is `full`; see [Runtime validation](../configuration.md#runtime-validation).

SONiC routers export all three device [telemetry](../network-scenarios.md#telemetry) kinds over the management network.

To check the generated SONiC configuration against the environment's validation contract before deployment, add `--static-validation`. Batfish then reads each router's `config_db.json` and `frr.conf`; [Batfish static validation](../../../specs/scenario-validation.md#batfish-static-validation) lists what it models. [Router platforms](../../../specs/failure-reference.md#router-platforms) lists how failures act on SONiC routers.

<a id="telemetry-exporters-by-platform"></a><a id="management-network"></a>

[Telemetry exporters by platform](../network-scenarios.md#telemetry-exporters-by-platform) lists what each router platform exports and how exporters reach the collector.
