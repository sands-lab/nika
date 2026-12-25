---
scope:
  - src/nika/failures/**
  - src/nika/platforms/fault_ops_facets.py
  - specs/failure-sources.json
  - scripts/failure_sources.py
tests:
  - tests/documentation/test_failure_sources.py
  - tests/documentation/test_coverage_matrix.py
  - tests/nika/failures/test_scenario_failure_compat.py
  - tests/nika/failures/test_router_fault_ops.py
status: implemented
---

# Failure injection and verification

Every registered failure ID has exactly one entry in [`failure-sources.json`](failure-sources.json). The entry specifies the target, injection inputs, observable effects and evidence needed to accept an injection, together with the public sources behind the mechanism. The [generated failure catalog](generated/failures/README.md) renders these entries as one page per taxonomy category. This file defines the fields and the rules shared across failures; the [lifecycle contract](fault-lifecycle.md) defines registration, compatibility, injection, recovery and evidence rules for failure code.

## Catalog fields

Each failure has a section on its category page, addressable as `generated/failures/<category>.md#<failure_id>`.

| Field | Meaning |
| --- | --- |
| Root cause | Short name of the root cause the failure models. |
| Scenarios | A [compatibility set](#compatibility-sets) or explicit scenario IDs where the failure can be generated. |
| Parameters | Fields of the failure's `Params` model, with defaults where the model sets one. |
| Injection method | What NIKA changes, on which node or host interface, and how recovery differs from a plain reversal when it does. |
| Trigger and signal | The symptoms an agent can observe through its tools once the fault is active. |
| Verification evidence | What NIKA reads back to accept the injection, what end-to-end tests observe, and the ground-truth resource. |
| Router platforms | Behavior on IOS XR, RouterOS and SONiC, present only for failures that change native router state. |
| Sources | Public evidence titles. The JSON entry holds the exact passage, locator, correspondence and limitation of each source. |
| Implementation | The registered class, which must match `implementation` and `symbol` in the JSON entry. |

A category page also carries authored notes that apply to several failures in that category, such as target requirements, oracle requirements and version differences between release engines.

## Edit and regenerate

Edit only [`failure-sources.json`](failure-sources.json). The `failures` object holds one entry per failure ID, and the `categories` object holds each taxonomy category's title, introduction and notes as Markdown lines. Write relative links in catalog prose as paths from `specs/`; the renderer rewrites them for each generated page. Then regenerate the pages and the canonical JSON layout:

```shell
uv run python scripts/failure_sources.py --require-complete --write-docs
```

[`tests/documentation/test_failure_sources.py`](../tests/documentation/test_failure_sources.py) fails when a registered failure lacks an entry or a reference field, when the implementation path or class differs from the registry, or when `failure-sources.json` or any file under `generated/failures/` differs from the script's output. Never edit the generated pages by hand.

## Compatibility sets

These labels group scenarios by tag. Use the failure's `TAGS` and `COMPATIBLE_COLUMNS` to decide compatibility for each deployment. A tag match means that the scenario exposes the required device family. Injection still requires a suitable target inside the selected scenario.

| Set | Scenario IDs |
| --- | --- |
| **All** | All registered scenarios |
| **Host L2** | `dc_clos`, `campus_lan`, `enterprise_branch`, `sdn_l3_clos`, `p4_dc_fabric`, `p4_dc_gateway`, `k8s_lab`, `llmd_lab` |
| **Routed host** | `dc_clos`, `campus_lan`, `enterprise_branch`, `k8s_lab` |
| **FRR** | `dc_clos`, `campus_lan`, `enterprise_branch`, `isp_*`, `k8s_lab` |
| **BGP** | `dc_clos`, `enterprise_branch`, `isp_*`, `min3clos`, `k8s_lab`, `iosxr_simple_bgp`, `routeros_simple_bgp` |
| **RPKI** | `isp_abilene_ebgp_rpki`, `isp_geant_ebgp_rpki` |
| **OSPF** | `campus_lan`, `isp_*` |
| **IS-IS** | `isp_*` |
| **DNS** | `dc_clos` and `campus_lan` |
| **HTTP** | `dc_clos`, `campus_lan`, `enterprise_branch`, `sdn_l3_clos`, `p4_dc_fabric`, `p4_dc_gateway`, and `llmd_lab` |
| **DHCP** | `campus_lan` |
| **SDN** | `sdn_l3_clos` |
| **P4** | `p4_dc_fabric`, `p4_dc_gateway` |
| **Kubernetes** | `k8s_lab`, `llmd_lab` |
| **VPN** | `enterprise_branch` |

For base `isp_*` scenarios, OSPF failures require `--igp ospf` and IS-IS failures require `--igp isis`; BGP failures require `--bgp-mode ibgp_rr` or `ebgp`. `bgp_max_prefix_exceeded` requires `isp_abilene` or `isp_geant` with `--bgp-mode ebgp`. `bgp_ttl_security_mismatch` requires `--bgp-mode ebgp`. `bgp_rpki_invalid_route_leak` requires `isp_abilene_ebgp_rpki` or `isp_geant_ebgp_rpki` (Kathara+FRR+Routinator). Generated benchmark rows select those scenario IDs. Generic link failures and dual-backend BGP/ACL/static faults expand onto both Kathará+FRR and Containerlab, within the [Containerlab ISP size cap](../docs/operations/scenarios/isp-wan-vendor.md#sndlib-isp-scenarios). Other ISP failures stay Kathará-only. SONiC routers route with FRR, so failures in the **FRR** set also run on `min3clos` and Containerlab ISP environments when `--device-profile sonic`. [Router platforms](#router-platforms) lists which failures run on SR Linux, IOS XR, RouterOS, and SONiC.

## Router platforms

Failures that change a router's own state run on FRR by default. On SR Linux they run through the failure's Containerlab branch. On IOS XR, RouterOS and SONiC they run through a fault-operations provider: `src/nika/platforms/<platform>/fault_ops` implements the `RouterFaultOps` operations of [`fault_ops_facets.py`](../src/nika/platforms/fault_ops_facets.py), and a failure targets a platform's routers only when the provider implements every operation in the failure's `native_router_operations`. Failures that act on the container link outside the router OS (`link_down`, `link_flap`, `link_capacity_bottleneck`, `link_packet_corruption`) run on every platform the backend supports.

The [router platform table](generated/failures/README.md#router-platforms) lists, for each failure with native support, how it acts on IOS XR, RouterOS and SONiC, or why a platform is excluded. The same text appears under **Router platforms** in each failure's section.

Without `supported_backends`, a failure runs on Kathara and, on Containerlab, only on SONiC routers. A failure with an SR Linux implementation lists `containerlab` in `supported_backends`.

Match each failure's required operations against the selected profile at generation time. A supported platform still needs a concrete target. See [target selection](fault-lifecycle.md#compatibility-and-targets) and the [coverage matrix](generated/coverage-matrix.md).

## Verification evidence

The **Verification evidence** field states what NIKA reads back after injection and what end-to-end tests observe. It follows the [injection rules](fault-lifecycle.md#injection-evidence-and-diagnosis): `verify_fault()` proves only that the injection artifacts exist (nft, tc, configuration, process or quota state), and a separate symptom check observes the network effect against a healthy baseline. Missing output never proves absence. The field also names the ground-truth resource, such as an undirected link, an interface or a node, that scoring credits for localization.

The evidence and sources stay out of agent-visible metadata. A failure's `description` names the root cause without injection methods, artifact names or verification evidence.

## Registered failures

The [failure catalog index](generated/failures/README.md) lists every failure ID with its category and root cause. The headings below link each taxonomy category to its page.

### Link & Interface

Link detachment, carrier loss, flapping, capacity limits, packet corruption, and silent egress loss: [`link_interface`](generated/failures/link_interface.md).

### Routing & Control Plane

BGP, OSPF and IS-IS configuration and adjacency, VRF route targets, and routing-daemon availability: [`routing_control_plane`](generated/failures/routing_control_plane.md).

### Forwarding, Encapsulation & Policy

ACLs, static black holes, RIB/FIB consistency, SDN flow rules, P4 tables and pipelines, MTU, WireGuard tunnels, Kubernetes network policy and VXLAN, forwarding-device faults, and the latent backup-path task: [`forwarding_encapsulation_policy`](generated/failures/forwarding_encapsulation_policy.md).

### Service Networking

Kubernetes ClusterIP routing, Service ports and selectors, Ingress class and rate limits, load balancers, and NAT state: [`service_networking`](generated/failures/service_networking.md).

### Management & Orchestration Plane

Kubernetes API-server reachability, Deployments, readiness probes, node taints and CoreDNS forwarding, plus SDN controller and southbound channel faults: [`management_orchestration_plane`](generated/failures/management_orchestration_plane.md).

### Addressing, Neighbor & Naming

Host addressing, gateway and resolver settings, IP and MAC conflicts, DHCP, DNS records, service and latency, and the custom DNS target requirements: [`addressing_neighbor_naming`](generated/failures/addressing_neighbor_naming.md).

### Endpoint & Application

Sender and receiver resource contention and expired server TLS certificates: [`endpoint_application`](generated/failures/endpoint_application.md).

### Traffic, Queueing & Resource

Incast queueing, overlay QoS, P4 ECN thresholds, and receiver-limited TCP windows: [`traffic_queueing_resource`](generated/failures/traffic_queueing_resource.md).

### Security

ARP cache poisoning, BGP hijacking, DHCP spoofing, and SYN and HTTP floods: [`security`](generated/failures/security.md).
