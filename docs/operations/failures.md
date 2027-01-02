# Find a failure

List the available failures, then look up the inputs for one of them.

```shell
uv run nika failure list
uv run nika failure describe link_down
```

Use the [task browser](cli-reference.md#browse-and-try-an-example-case) to choose an environment and a valid target. To run a published task, use the [release task list](../benchmarks/benchmark-configuration.md#run-a-published-task).

## Registered failures

Choose a domain below to see its failure IDs, parameters, expected symptoms and verification checks. The [coverage matrix](../../specs/generated/coverage-matrix.md) shows which environments support each failure.

## Domain boundaries

| Domain | Boundary |
| --- | --- |
| [Link & Interface](../../specs/failure-reference.md#link--interface) | Link attachment, interface state, flapping, packet corruption, and capacity bottlenecks. |
| [Routing & Control Plane](../../specs/failure-reference.md#routing--control-plane) | BGP, OSPF, and IS-IS route computation, advertisements, adjacency, and routing-daemon availability. |
| [Forwarding, Encapsulation & Policy](../../specs/failure-reference.md#forwarding-encapsulation--policy) | ACLs, static forwarding, RIB/FIB consistency, SDN rules, P4 pipelines, MTU behavior, WireGuard and Kubernetes VXLAN encapsulation, and Kubernetes NetworkPolicy. |
| [Service Networking](../../specs/failure-reference.md#service-networking) | Kubernetes ClusterIP forwarding, Service port mapping, Service selector matching, Ingress class selection and rate limits, and load-balancer operation and address advertisement. |
| [Management & Orchestration Plane](../../specs/failure-reference.md#management--orchestration-plane) | Kubernetes API-server reachability, Kubernetes Deployment replica counts and readiness probes, node taints, SDN controller availability, controller southbound management channels, and switch identity at the controller. |
| [Addressing, Neighbor & Naming](../../specs/failure-reference.md#addressing-neighbor--naming) | IP and MAC assignment, ARP, DHCP, DNS data, DNS reachability, and name resolution. |
| [Endpoint & Application](../../specs/failure-reference.md#endpoint--application) | Endpoint resource contention, application delay, and server TLS certificate validity. |
| [Traffic, Queueing & Resource](../../specs/failure-reference.md#traffic-queueing--resource) | Offered load, queueing, and end-host resource constraints. |
| [Security](../../specs/failure-reference.md#security) | Attacks, spoofing, and poisoning. |

Run `uv run nika failure list` for the current failure catalog, or check the generated [coverage matrix](../../specs/generated/coverage-matrix.md) for environment compatibility and release coverage. The [candidate pool](../../benchmark/working/pool/) also includes healthy controls; the [working matrix](../benchmarks/benchmark-configuration.md#working-matrix) selects a smaller runnable subset.

## Router platforms

Check the [router requirements](multi-vendor-routers.md) for the selected environment. A router may support a protocol without supporting every fault that affects it.

### Link & Interface

NIKA applies `link_flap`, `link_capacity_bottleneck`, `link_packet_corruption` and `silent_egress_packet_loss` on the Docker host, so select a data link with two endpoints. A flapping link loses carrier at both ends on both backends. See the [link checks](../../specs/failure-reference.md#link--interface).

## Recovery

`sender_resource_contention`, `receiver_resource_contention` and `tcp_syn_flood_attack` run until recovery or session close. Their `duration` input does not set a timer. Clients may need to retry transfers opened while the receiver was rate limited.

## Public sources

The [failure reference](../../specs/failure-reference.md) links each failure to public evidence. Search the [source catalog](../../specs/failure-sources.json) by failure ID for the passage and what it establishes.
