"""Run traffic programs on Kubernetes nodes as host-network pods.

k3s nodes have no Python, so a background traffic profile
(:mod:`nika.traffic.profiles`) cannot start its programs there with an exec.
Each program instead runs in a pod pinned to its node with ``hostNetwork``: it
uses the node's addresses and routes, as a program on the node would. The
image is one the lab already caches, so no registry access is needed.
"""

from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Iterable

from nika.config import pkg_path
from nika.net_env.base import NetworkEnvBase
from nika.runtime.base import LabRuntime
from nika.service.lab.k8s_api import KUBECONFIG_PATH
from nika.traffic.profiles import POD_APPS_DIR
from nika.traffic.workload import (
    BusinessWorkload,
    Workload,
    WorkloadProcess,
    start_workload,
)

# Per-node monitoring agent image and k3s container ulimits shared by Kubernetes labs.
K8S_AGENT_IMAGE = "busybox:1.37.0-musl@sha256:5cec3fc171c87218698e85a52af7087de727372aae264a787b8112901a5b0092"
K3S_ULIMITS = ("nproc=65535", "nofile=65535")

NAMESPACE = "backup"
APPS_CONFIGMAP = "backup-apps"
APPS_DIR = POD_APPS_DIR
READY_TIMEOUT_SEC = 180
# Pods must still run, without restarts, this long after they become ready.
SETTLE_SEC = 5


def _pod_name(process: WorkloadProcess) -> str:
    return re.sub(r"[^a-z0-9-]", "-", f"{process.command}-{process.node}".lower())


def _manifest(processes: list[WorkloadProcess], image: str) -> dict:
    apps = sorted({p.app for p in processes})
    items: list[dict] = [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NAMESPACE}},
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": APPS_CONFIGMAP, "namespace": NAMESPACE},
            "data": {
                f"{app}.py": pkg_path("traffic", "apps", f"{app}.py").read_text(
                    encoding="utf-8"
                )
                for app in apps
            },
        },
    ]
    for process in processes:
        items.append(
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {
                    "name": _pod_name(process),
                    "namespace": NAMESPACE,
                    "labels": {"app": process.command},
                },
                "spec": {
                    "nodeName": process.node,
                    "hostNetwork": True,
                    "dnsPolicy": "ClusterFirstWithHostNet",
                    "tolerations": [{"operator": "Exists"}],
                    "containers": [
                        {
                            "name": process.command,
                            "image": image,
                            "imagePullPolicy": "Never",
                            "command": [
                                "python3",
                                f"{APPS_DIR}/{process.app}.py",
                                *process.args,
                            ],
                            "volumeMounts": [{"name": "apps", "mountPath": APPS_DIR}],
                            "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}},
                        }
                    ],
                    "volumes": [
                        {"name": "apps", "configMap": {"name": APPS_CONFIGMAP}}
                    ],
                },
            }
        )
    return {"apiVersion": "v1", "kind": "List", "items": items}


def start_pod_programs(
    runtime: LabRuntime,
    controller: str,
    processes: Iterable[WorkloadProcess],
    image: str,
) -> None:
    """Apply one pod per process from ``controller`` and wait until all run.

    Idempotent: re-applying the same pods changes nothing. Raises
    ``RuntimeError`` when a pod does not become ready or restarts.
    """
    processes = list(processes)
    if not processes:
        return
    encoded = base64.b64encode(
        json.dumps(_manifest(processes, image)).encode()
    ).decode()
    runtime.exec(
        controller,
        f"printf '%s' {encoded} | base64 -d | kubectl apply -f - >/dev/null",
        timeout=60,
    )
    names = [_pod_name(p) for p in processes]
    runtime.exec(
        controller,
        f"kubectl -n {NAMESPACE} wait --for=condition=Ready "
        f"--timeout={READY_TIMEOUT_SEC}s pod {' '.join(names)} >/dev/null 2>&1",
        timeout=READY_TIMEOUT_SEC + 30,
    )
    time.sleep(SETTLE_SEC)
    status = runtime.exec(
        controller,
        # A list query keeps ``.items`` even when only one pod runs.
        f"kubectl -n {NAMESPACE} get pods -o jsonpath="
        "'{range .items[*]}{.metadata.name} {.status.phase} "
        '{.status.containerStatuses[0].restartCount}{"\\n"}{end}\'',
        timeout=30,
    )
    running = {
        parts[0]
        for parts in (line.split() for line in status.splitlines())
        if len(parts) == 3 and parts[1] == "Running" and parts[2] == "0"
    }
    failed = sorted(set(names) - running)
    if failed:
        raise RuntimeError(f"traffic pods did not start: {', '.join(failed)}")


class K8sTrafficPods(NetworkEnvBase):
    """Run background traffic programs of k3s nodes as pods.

    A lab sets ``TRAFFIC_POD_IMAGE`` to a cached image with Python 3 and
    keeps its k3s nodes in ``kubernetes_nodes`` and its control plane on
    ``controller``.
    """

    def _prepare_runtime_files(self) -> None:
        raise NotImplementedError

    def sync_client_hosts(self) -> None:
        raise NotImplementedError

    TRAFFIC_POD_IMAGE: str
    kubernetes_nodes: list[str]

    def traffic_pod_nodes(self) -> frozenset[str]:
        return frozenset(self.kubernetes_nodes or ())

    def stop_traffic_programs(self) -> None:
        self.get_runtime().exec(
            "controller",
            f"kubectl delete namespace {NAMESPACE} --ignore-not-found --wait=true "
            "--timeout=120s >/dev/null 2>&1 || true",
            timeout=150,
        )

    def start_traffic_programs(self, workload: Workload) -> None:
        # Only task traffic belongs to the disposable backup namespace.
        if isinstance(workload, BusinessWorkload):
            return super().start_traffic_programs(workload)

        pod_nodes = self.traffic_pod_nodes()
        runtime = self.get_runtime()
        start_workload(
            runtime,
            Workload(
                processes=tuple(
                    p for p in workload.processes if p.node not in pod_nodes
                )
            ),
        )
        start_pod_programs(
            runtime,
            "controller",
            [p for p in workload.processes if p.node in pod_nodes],
            self.TRAFFIC_POD_IMAGE,
        )

    def post_deploy(self):
        self.sync_client_hosts()
        port = self.metadata.get("k8s_controller_port")
        if port is None:
            return
        from nika.net_env.utils.kathara.kubeconfig_export import (
            write_host_kubeconfig,
        )

        if self.runtime_workdir is None:
            self._prepare_runtime_files()
        if self.runtime_workdir is None:
            raise RuntimeError("Missing Kubernetes runtime directory")
        write_host_kubeconfig(
            controller_machine=self.require_lab().machines["controller"],
            remote_kubeconfig_path=KUBECONFIG_PATH,
            runtime_workdir=self.runtime_workdir,
            port=int(port),
            metadata=self.metadata,
        )
