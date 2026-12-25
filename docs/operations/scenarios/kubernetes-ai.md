# Kubernetes and AI inference environments

Use these environments to test how an agent diagnoses faults that combine Kubernetes state with network behavior. `k8s_lab` places a k3s cluster in a routed FRR fabric with sample web applications, and `llmd_lab` runs a simulated llm-d inference service on a flat L2 cluster without GPUs.

```shell
uv run nika env run k8s_lab
uv run nika env run llmd_lab -s s
uv run nika session close --session_id SESSION_ID
```

Both run on Kathará. Size sets the number of k3s nodes and defaults to `m`:

| Size | k3s workers | k3s nodes, with the server |
| --- | ---: | ---: |
| `s` | 3 | 4 |
| `m` | 5 | 6 |
| `l` | 8 | 9 |

The first deployment downloads the cluster images, so the host needs registry access. Concurrent Kubernetes environments can exhaust the host's inotify capacity; see [Concurrency and `--batch-size`](../network-scenarios.md#concurrency-and---batch-size).

---

The sections below describe each environment, then the cluster nodes, image preparation, and startup progress they share.

## `k8s_lab`

![k8s_lab topology: two core routers connect the k3s worker pod and an exit pod that leads through two external autonomous systems to the client.](../../../assets/images/kathara_k3s_lab_topo.png)

NIKA defines a two-pod FRR fat-tree around the cluster. Pod 1 hosts the k3s nodes; pod 2 provides an exit path to external ASes and a client. BGP unnumbered connects the fabric. MetalLB advertises LoadBalancer addresses through BGP, NGINX provides ingress, and the sample `word` and `weather` applications use PostgreSQL and persistent volumes.

The k3s workers connect to `https://201.1.1.2:6443`, the controller's advertised API address, so bootstrap connections stay open when agents discover the server endpoint. The ingress service uses `externalTrafficPolicy: Local`, and required node affinity places its controller pod on worker nodes that have MetalLB BGP peers, so MetalLB can advertise the ingress VIP.

`dc_exit` is a plain Linux router with static routes and no routing daemon: it enters the data center through both `leaf_2_*` routers and defaults toward `as1r1`. MetalLB addresses (`101.0.0.0/8`) answer on their service ports only. The k3s workers and the `leaf_2_*` routers discard unused addresses in the `101.0.0.0/8` and `201.0.0.0/8` aggregates, so ICMP to the ingress VIP times out instead of looping, while HTTP and HTTPS work.

The client browses both applications through the ingress (`http://datacenter.com/word` and `/weather`) every few seconds, and a per-node `uptime-agent` DaemonSet in the `monitoring` namespace calls them through their Service names.

Verification checks the BGP fabric, all expected Ready nodes for the selected size, cross-leaf reachability, ingress addressing, and both applications.

## `llmd_lab`

NIKA connects the controller, the worker nodes for the selected size, and a client to one L2 domain on `200.0.0.0/24`. MetalLB runs in L2 mode. Gateway API resources route requests through an InferencePool and endpoint picker to prefill and decode pods; `llm-d-inference-sim` models prefill and decode delays without GPUs.

```text
controller  worker1  worker2  worker3  worker4  worker5  client
     \         |        |        |        |        |      /
                 shared L2: 200.0.0.0/24
                            |
              Gateway -> InferencePool -> EPP
                            |
                   prefill and decode pods
```

The client sends chat completions to the gateway (`http://llmd/v1/chat/completions`) every few seconds and repeatedly downloads a dataset from the web server (`http://200.0.0.8/dataset.bin`). A per-node `uptime-agent` DaemonSet in the `monitoring` namespace sends inference requests to the gateway Service.

Use this environment for Kubernetes service, DNS, policy, and inference-routing faults without a routed fabric. Verification checks node readiness, the llm-d and gateway pods, the LoadBalancer address, model discovery, and a simulated chat completion.

## Cluster nodes and tools

Both environments run their k3s nodes on the `nika/k3s` image. On these nodes, `curl_web_test` measures HTTP and HTTPS requests, and [packet capture](../../agents/mcp-servers.md#capture-packets), `iperf_test`, and `active_tcp_probe` work as on other hosts; see [base tools](../../agents/mcp-servers.md#run-commands-on-environment-nodes). Agents inspect cluster state with the [Kubernetes diagnosis tools](../../agents/mcp-servers.md#kubernetes-k8s_mcp_server). NIKA exports a session-specific kubeconfig after verification.

If startup reports an exited k3s node, inspect the reported container state and log tail. For inotify exhaustion, follow [Host inotify limits too low](../troubleshooting.md#host-inotify-limits-too-low-k3s--xrd).

## Workload images

Before it creates the environment, NIKA downloads every in-cluster image the environment needs, pinned by SHA256 digest, and caches it under `.nika_cache/`. A fresh host needs registry access for this step and must support the images' platform. With a warm, intact cache, NIKA prepares the workloads without registry access. Missing or corrupt images, unsupported platforms, and unavailable Helm charts stop deployment with an explicit error.

## Follow startup progress

Controller bootstrap has bounded waits for the API and each component. A failed manifest apply, a failed Helm install, an exited k3s container, or a terminal Pod configuration or process error reports the failed stage and aborts startup, and the session lifecycle removes that deployment's resources. Ordinary `Pending` and `ContainerCreating` states are allowed until their stage deadline. Watch progress in these places:

| Where | What it shows |
| --- | --- |
| stderr | `[k8s-cache]` for image preparation and node import; for interactive commands, `[env_verify_progress]` and `[env_verify]` for readiness checks |
| Session `nika.jsonl` | `env_preload_progress` and `env_verify_progress` events |
| `docker exec <controller> tail -f /var/log/startup.log` | Controller bootstrap stages, prefixed `[startup]` |

During iterative work, `nika env run <scenario> --no-redeploy` keeps an existing deployment of the environment when you only need a new session.
