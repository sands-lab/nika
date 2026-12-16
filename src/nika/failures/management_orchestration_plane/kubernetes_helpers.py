"""Target-resolution and oracle playbook helpers for Kubernetes control-plane faults."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from nika.failures.support.kubernetes.oracle_query import oracle_workload_query
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    OracleStep,
    contains,
    shell,
    tcp_connect_cmd,
)


def _declared_storage_nodes(net_env: Any) -> list[str]:
    return list(getattr(net_env, "kubernetes_storage_nodes", None) or [])


def _unserved_port(container: dict) -> int:
    """Return the first port above the container's own that it does not declare."""
    declared = {
        int(item["containerPort"])
        for item in container.get("ports") or ()
        if item.get("containerPort")
    }
    for handler in ("httpGet", "tcpSocket", "grpc"):
        port = ((container.get("readinessProbe") or {}).get(handler) or {}).get("port")
        if isinstance(port, int):
            declared.add(port)
    port = min(declared, default=8080) % 65535 + 1
    while port in declared:
        port = port % 65535 + 1
    return port


def worker_partition_oracle_playbook(
    control: str, worker: str, port: int, apiserver_address: str
) -> OraclePlaybook:
    """Build the diagnostic oracle playbook for a worker-to-apiserver partition."""
    # Workers join the API server by the control plane's lab name.
    server = apiserver_address or control

    def node_query(template: str) -> Callable[[Mapping[str, str]], dict[str, Any]]:
        def args(outputs: Mapping[str, str]) -> dict[str, Any]:
            match = re.search(r"^node_name (\S+)$", outputs.get("node_name", ""), re.M)
            # An unknown name makes kubectl fail rather than match another node.
            node = match.group(1) if match else "NODE_UNKNOWN"
            return {
                "host_name": control,
                "command": f"kubectl {template.format(node=node)} 2>&1 | head -20",
                "timeout": 30,
            }

        return args

    return OraclePlaybook(
        finding=(
            f"Packet filter rules on {worker} drop its TCP/{port} traffic to the "
            f"API server on {control}, so the kubelet cannot post status and the "
            "node goes NotReady while it stays up and reachable."
        ),
        steps=[
            shell(
                worker,
                "echo node_name $(hostname)",
                f"Read {worker}'s hostname, which k3s registers as its node name.",
                contains(r"^node_name \S+$", "the hostname is known"),
                save_as="node_name",
            ),
            OracleStep(
                f"Read the Kubernetes node status of {worker}: it is NotReady.",
                "exec_shell",
                node_query("get node {node} --no-headers"),
                contains(r"^\S+\s+NotReady\b", f"{worker} is NotReady"),
                evidence=True,
                attempts=6,
            ),
            OracleStep(
                f"Read {worker}'s conditions: the kubelet stopped posting status.",
                "exec_shell",
                node_query(
                    "get node {node} -o jsonpath='{{range .status.conditions[*]}}"
                    '{{.type}}={{.status}} {{.reason}}{{"\\n"}}{{end}}\''
                ),
                contains(
                    r"^Ready=Unknown NodeStatusUnknown$",
                    "Ready is Unknown because the kubelet stopped posting status",
                ),
            ),
            shell(
                worker,
                "ps -eo args | grep -E '[k]3s agent' || echo NO_PROCESS",
                f"Check that the k3s agent (kubelet) is still running on {worker}.",
                contains(r"k3s agent", "the k3s agent process is running"),
                evidence=True,
            ),
            shell(
                worker,
                f"ping -c 2 -W 1 {server} 2>&1 | grep -E 'received'; "
                f"echo apiserver {server}:{port} $({tcp_connect_cmd(server, port)})",
                f"From {worker}, ping the control plane and open the API server port.",
                contains(
                    r"\b[1-9] (packets )?received(?s:.*)^apiserver \S+ NO_CONNECT$",
                    f"the control plane answers ping but TCP/{port} does not connect",
                ),
                evidence=True,
                timeout=20,
            ),
            shell(
                worker,
                f"iptables-save 2>/dev/null | grep -E -- '--dport {port} .*-j (DROP|REJECT)' "
                "| head -20",
                f"Inspect the packet filter on {worker}.",
                contains(
                    rf"-p tcp .*--dport {port} -j (DROP|REJECT)",
                    f"iptables drops TCP/{port} toward the API server",
                ),
                evidence=True,
            ),
        ],
    )


def deployment_replicas_zero_oracle_playbook(
    control: str, params: Any
) -> OraclePlaybook:
    """Build the diagnostic oracle playbook for a Deployment scaled to zero replicas."""

    def scaled_zero(output):
        items = json.loads(output)["items"]
        for deploy in items:
            if deploy["kind"] != "Deployment":
                continue
            meta, spec = deploy["metadata"], deploy["spec"]
            if params.deployment_name and meta["name"] != params.deployment_name:
                continue
            if params.namespace and meta["namespace"] != params.namespace:
                continue
            status = deploy.get("status", {})
            labels = spec["selector"]["matchLabels"]
            if (
                spec.get("replicas") == 0
                and status.get("observedGeneration", 0) >= meta["generation"]
                and status.get("replicas", 0) == 0
                and not any(
                    p["kind"] == "Pod"
                    and p["metadata"]["namespace"] == meta["namespace"]
                    and all(
                        p["metadata"].get("labels", {}).get(k) == v
                        for k, v in labels.items()
                    )
                    for p in items
                )
            ):
                return True
        return False

    return OraclePlaybook(
        finding="The Deployment explicitly requests zero replicas and has no Pods. The controller has converged to that requested scale.",
        steps=[
            shell(
                control,
                oracle_workload_query(
                    "deployments,pods",
                    "replicas observedGeneration generation selector matchLabels template",
                ),
                "Read desired replica counts, controller generations, and remaining workload Pods.",
                Check(
                    "A Deployment requests zero replicas and has no remaining Pods, distinguishing explicit scale-down from failed readiness or scheduling.",
                    scaled_zero,
                ),
                evidence=True,
                attempts=36,
                timeout=30,
            )
        ],
    )


def node_taint_oracle_playbook(control: str, params: Any) -> OraclePlaybook:
    """Build the diagnostic oracle playbook for an untolerated NoExecute node taint."""

    def taint_blocks_workload(output):
        items = json.loads(output)["items"]
        for node in items:
            if node["kind"] != "Node":
                continue
            meta = node["metadata"]
            if params.node_name and params.node_name not in {
                meta["name"],
                meta.get("labels", {}).get("kubernetes.io/hostname"),
            }:
                continue
            if not any(
                c["type"] == "Ready" and c["status"] == "True"
                for c in node.get("status", {}).get("conditions", [])
            ) or not any(
                t.get("key") == params.taint_key
                and t.get("value") == params.taint_value
                and t.get("effect") == "NoExecute"
                for t in node["spec"].get("taints", [])
            ):
                continue
            if any(
                p["kind"] == "Pod"
                and p.get("status", {}).get("phase") == "Pending"
                and any(
                    c.get("type") == "PodScheduled"
                    and c.get("status") == "False"
                    and c.get("reason") == "Unschedulable"
                    and "untolerated taint" in c.get("message", "").lower()
                    and params.taint_key in c.get("message", "")
                    for c in p.get("status", {}).get("conditions", [])
                )
                for p in items
            ):
                return True
        return False

    return OraclePlaybook(
        finding="A Ready node carries an untolerated NoExecute taint. The evicted workload remains Pending because scheduling rejects that taint.",
        steps=[
            shell(
                control,
                oracle_workload_query(
                    "nodes,pods",
                    "taints key value effect conditions type reason message phase",
                ),
                "Read node readiness and taints, then check the Pending workload's scheduling condition.",
                Check(
                    "The node is Ready with a NoExecute taint, and a Pending Pod reports that taint as untolerated, distinguishing eviction from node failure.",
                    taint_blocks_workload,
                ),
                evidence=True,
                attempts=36,
                timeout=30,
            )
        ],
    )


def readiness_probe_oracle_playbook(control: str, params: Any) -> OraclePlaybook:
    """Build the diagnostic oracle playbook for a readiness probe on an unserved port."""

    def bad_readiness(output):
        items = json.loads(output)["items"]
        for deploy in items:
            if deploy["kind"] != "Deployment" or deploy["spec"].get("replicas", 1) < 1:
                continue
            meta = deploy["metadata"]
            if params.deployment_name and meta["name"] != params.deployment_name:
                continue
            if params.namespace and meta["namespace"] != params.namespace:
                continue
            labels = deploy["spec"]["selector"]["matchLabels"]
            pods = [
                p
                for p in items
                if p["kind"] == "Pod"
                and p["metadata"]["namespace"] == meta["namespace"]
                and not p["metadata"].get("deletionTimestamp")
                and all(
                    p["metadata"].get("labels", {}).get(k) == v
                    for k, v in labels.items()
                )
            ]
            if not pods:
                continue
            for pod in pods:
                statuses = pod.get("status", {}).get("containerStatuses", [])
                if not statuses or not all(
                    s.get("state", {}).get("running") and not s.get("ready")
                    for s in statuses
                ):
                    break
                container = pod["spec"]["containers"][0]
                probe = container.get("readinessProbe", {})
                port = next(
                    (
                        probe[h].get("port")
                        for h in ("httpGet", "tcpSocket", "grpc")
                        if h in probe
                    ),
                    None,
                )
                if not isinstance(port, int) or port in {
                    p["containerPort"] for p in container.get("ports", [])
                }:
                    break
                if not any(
                    e["kind"] == "Event"
                    and e.get("involvedObject", {}).get("uid") == pod["metadata"]["uid"]
                    and "readiness probe failed" in e.get("message", "").lower()
                    and str(port) in e.get("message", "")
                    for e in items
                ):
                    break
            else:
                return True
        return False

    return OraclePlaybook(
        finding="The Deployment requests running replicas, but readiness probes address an undeclared port and kubelet reports probe connection failures on that port.",
        steps=[
            shell(
                control,
                oracle_workload_query(
                    "deployments,pods,events",
                    "replicas selector matchLabels containers ports containerPort readinessProbe httpGet tcpSocket grpc port path containerStatuses ready state running startedAt involvedObject message uid",
                ),
                "Compare Pod readiness probes with application ports and kubelet probe-failure events.",
                Check(
                    "Running containers are unready with failed readiness probes on an undeclared port, distinguishing probe misconfiguration from zero replicas or application crashes.",
                    bad_readiness,
                ),
                evidence=True,
                attempts=36,
                timeout=30,
            )
        ],
    )
