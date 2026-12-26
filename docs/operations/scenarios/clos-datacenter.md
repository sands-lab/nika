# Data-center Clos environments

Use these environments to test how an agent diagnoses routing, forwarding, and service faults in a leaf-spine data-center fabric. `dc_clos` scales from 6 to 24 routers and runs on FRR, Cisco IOS XR, MikroTik RouterOS, Nokia SR Linux, or SONiC; `min3clos` is a fixed five-node fabric for quick Containerlab runs.

```shell
uv run nika env run dc_clos -s s
uv run nika session close --session_id SESSION_ID
```

Check the [backend requirements](../network-scenarios.md#backend-requirements) before you start a Containerlab or vendor-router variant. The programmable fabrics `sdn_l3_clos` and `p4_dc_fabric` reuse the same Clos design; see [Programmable SDN and P4 environments](programmable-sdn-p4.md).

---

The sections below describe the topology, addressing, platforms, and traffic of each Clos environment.

## Shared Clos design

`dc_clos`, `sdn_l3_clos`, and `p4_dc_fabric` use the same Clos design: every leaf connects to every spine, each leaf has one web endpoint, and the remaining endpoints are clients. Rack `i` uses `10.0.i.0/24`, gateway `.1`, and endpoint addresses from `.11`.

| Size | Spines | Leaves | Endpoints per leaf |
| --- | ---: | ---: | ---: |
| `s` | 2 | 4 | 3 |
| `m` | 4 | 8 | 4 |
| `l` | 8 | 16 | 4 |

Published benchmark releases keep their original topology bindings.

| Environment | Forwarding implementation | Additional services |
| --- | --- | --- |
| `dc_clos` | FRR eBGP between routers; a bridge joins each leaf's access ports | BIND on `web_1` serves the `fabric` zone |
| [`sdn_l3_clos`](programmable-sdn-p4.md#sdn_l3_clos) | ONOS installs OpenFlow rules and SELECT groups on Open vSwitch | Out-of-band controller network |
| [`p4_dc_fabric`](programmable-sdn-p4.md#p4_dc_fabric) | P4Runtime installs LPM entries and ActionSelector groups on BMv2 | Out-of-band controller network and search fan-out traffic |

The [construction and verification guide](../../../specs/scenario-verification.md#shared-clos-design) describes the common requirements and the checks specific to each implementation.

## `dc_clos`

In `dc_clos`, router ASNs start at 65001 in spine-then-leaf order, and inter-router links use `/31` networks from `172.16.0.0/16`. Clients browse names such as `web-2.fabric` and download `large.bin` (2 MB).

`dc_clos` runs on either backend. Kathará deploys FRR by default; Containerlab deploys Nokia SR Linux by default.

| Backend | `--device-profile` | Sizes |
| --- | --- | --- |
| Kathará | `frr` (default) | `s`, `m`, `l` |
| Kathará | `iosxr` (spines only; FRR keeps the bridged leaves) or `routeros` (all routers) | `s` |
| Containerlab | `nokia_srlinux` (default) or `sonic` | `s`, `m`, `l` |

```shell
uv run nika env run dc_clos -s s --backend containerlab
uv run nika env run dc_clos -s s --backend containerlab --device-profile sonic
```

[ISP and vendor router environments](isp-wan-vendor.md) describes the image setup and behavior of each router platform.

## `min3clos`

NIKA ports Containerlab's `min-clos` example into its runtime and verification contracts. One Nokia SR Linux spine connects two SR Linux leaves, and one Linux client sits behind each leaf.

```text
client1 -- leaf1 -- spine -- leaf2 -- client2
```

The fabric uses eBGP (leaf AS 65001 and 65002, spine AS 65056). Its SR Linux configuration also enables OSPFv2 and IS-IS on fabric interfaces and the `system0` loopbacks (`30.0.0.1`-`30.0.0.3`, `3000:30::1`-`3000:30::3`). Fabric and client links are dual-stack. NIKA waits for gNMI, applies the router configuration with `gnmic`, configures both clients, and checks BGP plus IPv4 and IPv6 cross-leaf and loopback reachability. Use this fixed environment for SR Linux and Containerlab tests that do not need a larger topology.

With `--device-profile sonic`, the same addressing, OSPFv2, IS-IS, and eBGP sessions run on [SONiC routers](isp-wan-vendor.md#sonic-routers-on-containerlab).

```shell
uv run nika env run min3clos
uv run nika env run min3clos --device-profile sonic
```

The clients run [business traffic](../network-scenarios.md#business-traffic): they replicate data sets over HTTP (2 Mbit/s from `client1` to `client2`, 1 Mbit/s back), and `client1` keeps web sessions to a service on `client2`.

Besides BGP and link failures, `min3clos` runs ARP cache poisoning on a client and silent packet corruption in a fabric router on both platforms. Each client sits alone on a point-to-point link to its leaf, so failures that need several hosts on one segment, such as MAC or IP address conflicts, do not apply.
