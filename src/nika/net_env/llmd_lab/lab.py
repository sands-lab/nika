"""LLM disaggregated inference lab (llmd-lab).

A star topology with Kubernetes (k3s) deploying llm-d with disaggregated Prefill/Decode.
All nodes connect to a single bridged switch; the host stages workload images.
"""

import hashlib
import os
import platform
import shutil
import tarfile
import tempfile
import urllib.request
from pathlib import Path
from typing import ClassVar

import yaml
from Kathara.model.Lab import Lab

from nika.config import cache_dir
from nika.net_env.base import ProbePath
from nika.net_env.llmd_lab.topology import LLMDTopology
from nika.net_env.utils.k8s_base import K8sLabBase
from nika.net_env.utils.k8s_traffic_pods import (
    K3S_ULIMITS,
    K8S_AGENT_IMAGE,
)
from nika.net_env.utils.k8s_workload_cache import (
    K3S_NODE_IMAGE,
    K3S_SYSTEM_IMAGES,
    k3s_agent_args,
    k3s_server_args,
    mount_workload_cache,
)
from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
from nika.net_env.utils.static_http import static_http_commands
from nika.runtime.spec import NodeRole
from nika.traffic.workload import (
    BULK_DOWNLOAD,
    BusinessWorkload,
    WorkloadExercise,
    WorkloadProcess,
)
from nika.utils.locks import host_file_lock
from nika.utils.net import pick_free_port

cur_path = os.path.dirname(os.path.abspath(__file__))

_BASE_IMAGE = nika_image("base")

# Python 3 for background traffic programs on the k3s nodes.
_TRAFFIC_IMAGE = "python:3.12-alpine@sha256:e6dae589c1c05976188fd3bd019afd091445fc533ed2ea29001beddc7368a9c8"


INFERENCE_CHAT_URL = "http://llmd/v1/chat/completions"
INFERENCE_CHAT_BODY = (
    '{"model":"llm-d-sim","max_tokens":16,'
    '"messages":[{"role":"user","content":"Summarize the weekly report."}]}'
)

HELM_VERSION = "v3.21.3"
_HELM_ARCHIVE_SHA256 = {
    "amd64": "15e041a93a590dce8100f39385cd98c84a765c9e36aeeb9e2dc6ff9e4769e2e0",
    "arm64": "67f58155079ff9ffab98ba5c88daff0ed9b542f3a4732f5dd426dde7dd0f5244",
}
machine = platform.machine().lower()
if machine in ("x86_64", "amd64"):
    _HELM_ARCHITECTURE = "amd64"
elif machine in ("aarch64", "arm64"):
    _HELM_ARCHITECTURE = "arm64"
else:
    raise RuntimeError(f"Unsupported Helm host architecture: {machine}")
_HELM_ARCHIVE_URL = (
    f"https://get.helm.sh/helm-{HELM_VERSION}-linux-{_HELM_ARCHITECTURE}.tar.gz"
)
AGENTGATEWAY_VERSION = "v1.1.0"
_HELM_CHART_SHA256 = {
    "agentgateway-crds": "abc114babffc70061248d1526c0508357c39cfaada00640d1b60f4bc6cad3a1e",
    "agentgateway": "4c04f0ae3fc01869fd49d41cbbb246377e8a7c3d3b6ac7c665f2bbc68cf6c2b6",
}
HELM_CHART_SPECS = (
    ("agentgateway-crds", "oci://cr.agentgateway.dev/charts/agentgateway-crds"),
    ("agentgateway", "oci://cr.agentgateway.dev/charts/agentgateway"),
)
_DOWNLOAD_ATTEMPTS = 4
_DOWNLOAD_RETRY_BASE_SEC = 1.0


def _ensure_helm_binary() -> Path:
    """Download Helm on the host (k3s busybox wget has no HTTPS) and stage it for Kathara."""
    import time

    helm_dir = cache_dir() / "helm" / HELM_VERSION
    helm_bin = helm_dir / f"helm-{_HELM_ARCHITECTURE}"
    if helm_bin.is_file() and os.access(helm_bin, os.X_OK):
        return helm_bin

    helm_dir.mkdir(parents=True, exist_ok=True)
    with (
        host_file_lock(helm_dir / ".install.lock"),
        tempfile.TemporaryDirectory(dir=helm_dir) as tmp,
    ):
        if helm_bin.is_file() and os.access(helm_bin, os.X_OK):
            return helm_bin
        archive = Path(tmp) / "helm.tgz"
        for attempt in range(_DOWNLOAD_ATTEMPTS):
            try:
                with (
                    urllib.request.urlopen(_HELM_ARCHIVE_URL, timeout=60) as response,
                    archive.open("wb") as output,
                ):
                    shutil.copyfileobj(response, output)
                break
            except OSError:
                archive.unlink(missing_ok=True)
                if attempt + 1 >= _DOWNLOAD_ATTEMPTS:
                    raise
                time.sleep(_DOWNLOAD_RETRY_BASE_SEC * (2**attempt))
        with archive.open("rb") as handle:
            if (
                hashlib.file_digest(handle, "sha256").hexdigest()
                != _HELM_ARCHIVE_SHA256[_HELM_ARCHITECTURE]
            ):
                raise RuntimeError(
                    "Helm archive checksum does not match the pinned release"
                )
        with tarfile.open(archive, "r:gz") as tar:
            member = tar.getmember(f"linux-{_HELM_ARCHITECTURE}/helm")
            tar.extract(member, path=tmp, filter="data")
        extracted = Path(tmp) / f"linux-{_HELM_ARCHITECTURE}" / "helm"
        extracted.chmod(0o755)
        extracted.replace(helm_bin)
    return helm_bin


def ensure_helm_charts() -> list[Path]:
    """Download AgentGateway Helm charts on the host and return cached tgz paths."""
    import subprocess
    import time

    chart_dir = cache_dir() / "helm" / "charts"
    chart_dir.mkdir(parents=True, exist_ok=True)
    helm_bin = _ensure_helm_binary()
    chart_paths: list[Path] = []
    with host_file_lock(chart_dir / ".pull.lock"):
        for chart_name, oci_url in HELM_CHART_SPECS:
            chart_path = chart_dir / f"{chart_name}-{AGENTGATEWAY_VERSION}.tgz"
            if not chart_path.is_file():
                for attempt in range(_DOWNLOAD_ATTEMPTS):
                    try:
                        with tempfile.TemporaryDirectory(dir=chart_dir) as tmp:
                            subprocess.run(
                                [
                                    str(helm_bin),
                                    "pull",
                                    oci_url,
                                    "--version",
                                    AGENTGATEWAY_VERSION,
                                    "-d",
                                    tmp,
                                ],
                                check=True,
                                capture_output=True,
                                timeout=120,
                            )
                            staged = Path(tmp) / chart_path.name
                            with staged.open("rb") as handle:
                                if (
                                    hashlib.file_digest(handle, "sha256").hexdigest()
                                    != _HELM_CHART_SHA256[chart_name]
                                ):
                                    raise RuntimeError(
                                        f"Helm chart checksum mismatch: {chart_name}"
                                    )
                            staged.replace(chart_path)
                        break
                    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                        if attempt + 1 >= _DOWNLOAD_ATTEMPTS:
                            raise
                        time.sleep(_DOWNLOAD_RETRY_BASE_SEC * (2**attempt))
            with chart_path.open("rb") as handle:
                if (
                    hashlib.file_digest(handle, "sha256").hexdigest()
                    != _HELM_CHART_SHA256[chart_name]
                ):
                    raise RuntimeError(
                        f"Helm chart cache checksum mismatch: {chart_path}"
                    )
            chart_paths.append(chart_path)
    return chart_paths


class LLMDInferenceCluster(K8sLabBase):
    LAB_NAME: ClassVar[str] = "llmd_lab"
    OWNED_IMAGE_REPO_PREFIXES: ClassVar[tuple[str, ...]] = (
        "quay.io/metallb/",
        "ghcr.io/llm-d/",
        "cr.agentgateway.dev/",
    )
    PROBE_PEERS = {
        "client": "web",
    }
    DEFAULT_HOST_IMAGES = (K3S_NODE_IMAGE, _BASE_IMAGE)
    K8S_WORKLOAD_IMAGES = (
        *K3S_SYSTEM_IMAGES,
        "quay.io/metallb/controller:v0.16.1@sha256:f51ab515de9ccd20dc3dccb093e48df8adddac019326c456f449e55ba91b6420",
        "quay.io/metallb/speaker:v0.16.1@sha256:16561e96531e1852d5c229ad7fae6e994dcfa983ff7f4de6b6208b34a4e2ddbc",
        "ghcr.io/llm-d/llm-d-router-endpoint-picker:v0.9.0@sha256:873179822ab0895a37ea09f2112ca39a6ae50a26612561c8bfad7f9a8c5af6f5",
        "ghcr.io/llm-d/llm-d-router-disagg-sidecar:v0.9.0@sha256:4cc3f15f254c26df7611e3b92ff7c82f83ad4ecb325de639c9dfb32873c6ce90",
        "ghcr.io/llm-d/llm-d-inference-sim:latest@sha256:32144df791330a0006b747edfdf2b114a0fe728e023a9d1b3463eeb48d32abb9",
        # agentgateway Helm chart v1.1.0 (AGENTGATEWAY_VERSION):
        # the controller defaults to the chart appVersion and deploys proxies
        # with the same release tag.
        "cr.agentgateway.dev/controller:v1.1.0@sha256:0c4179780a3353a20f403ed51c764127f2806b6aa1a5ecb6da7655b5b27d7926",
        "cr.agentgateway.dev/agentgateway:v1.1.0@sha256:b5fd647604aa37eb2da372206a6681dfd613461e2445d89ba0b80e8439a4ff29",
        K8S_AGENT_IMAGE,
        _TRAFFIC_IMAGE,
    )
    # Runs background traffic programs on the k3s nodes.
    TRAFFIC_POD_IMAGE = _TRAFFIC_IMAGE
    VERIFY_MAX_WAIT_SEC = 1800
    VERIFY_RETRY_DELAY_SEC = 2
    # One sample can pass while pods and services still converge.
    VERIFY_STABLE_PASSES: ClassVar[int] = 2
    TOPO_LEVEL = "hard"

    @classmethod
    def cached_downloads(cls) -> dict[str, set[str]]:
        return {
            "helm": {HELM_VERSION, "charts"},
            "helm/charts": {
                f"{name}-{AGENTGATEWAY_VERSION}.tgz" for name, _ in HELM_CHART_SPECS
            },
        }

    @classmethod
    def prepare_k8s_image_cache(cls) -> None:
        ensure_helm_charts()

    def __init__(self, topo_size: str = "m", **kwargs):
        super().__init__(**kwargs)
        self.topo_size = topo_size
        self.topology = LLMDTopology(topo_size)
        self.lab = Lab(self.LAB_NAME)
        self.name = self.LAB_NAME
        self.desc = (
            "A star-topology Kubernetes (k3s) cluster running llm-d with disaggregated "
            "Prefill/Decode inference. All workload images are prepared on the host; "
            "uses Gateway API and inference extensions. "
            "The client sends inference requests to the llm-d gateway and pulls "
            "a dataset from the web server at all times, and a monitoring agent "
            "on every k3s node sends requests to the gateway through its "
            "Service name. Hosts resolve lab names (client, web, controller, "
            "workers, llmd) through static /etc/hosts entries; the lab runs no "
            "DNS server for lab names (cluster DNS serves pods only). "
            "The gateway address (llmd) is a MetalLB Layer 2 LoadBalancer IP "
            "that kube-proxy serves on TCP port 80 only, so ping to it gets "
            "no echo reply, only ICMP redirects; test it over HTTP. "
            # kubectl is only usable on the k3s server. Resource ids use device names or Kubernetes objects.
            "`kubectl` works only on controller (the k3s server); the worker "
            "devices ship the binary but have no kubeconfig. Resources are lab "
            "devices (identified by device name) or Kubernetes objects "
            "(identified by kind, namespace and name, as listed in the "
            "resource inventory)."
        )
        self.kubernetes_nodes = []

        # K3s machines: name -> (links, is_controller)
        _k3s_machines = {
            node: (["A"], node == "controller") for node in self.topology.addresses
        }

        all_machines = {}

        # k3s runs as PID 1 once lab networking and cgroup v2 are ready (#38).
        # Join and advertise the same lab address during agent bootstrap.
        controller_ip = self.topology.addresses["controller"]
        _k3s_server = (
            "--disable servicelb --disable traefik --write-kubeconfig-mode 644 "
            "--disable-default-registry-endpoint "
            f"--advertise-address {controller_ip} --tls-san {controller_ip}"
        )
        for name, (links, is_controller) in _k3s_machines.items():
            m = self.lab.new_machine(name, **{"image": K3S_NODE_IMAGE})
            mount_workload_cache(m, self.LAB_NAME)
            self.declare_machine(
                name,
                role=(NodeRole.CONTROLLER if is_controller else NodeRole.SERVER),
                capabilities=("linux", "k3s"),
                reachability_target=True,
            )
            m.add_meta("privileged", True)
            m.add_meta("bridged", True)
            for ulimit in K3S_ULIMITS:
                m.add_meta("ulimit", ulimit)
            m.add_meta("shell", "/bin/sh")
            m.add_meta("entrypoint", "/bin/sh")
            if is_controller:
                m.add_meta("args", k3s_server_args(_k3s_server))
                m.add_meta("env", "K3S_TOKEN=secret")
                m.add_meta("env", "VERIFY_CHECKSUM=false")
                m.add_meta("env", "KUBECONFIG=/etc/rancher/k3s/k3s.yaml")
                # Expose kubectl (6443) on a host port unique to this lab instance,
                # so concurrent sessions don't collide on a fixed port mapping.
                controller_kubectl_port = pick_free_port()
                m.add_meta("port", f"{controller_kubectl_port}:6443/tcp")
                self.metadata["k8s_controller_port"] = controller_kubectl_port
            else:
                m.add_meta("args", k3s_agent_args(controller_ip))
                m.add_meta("env", f"K3S_URL=https://{controller_ip}:6443")
                m.add_meta("env", "K3S_TOKEN=secret")
            for link in links:
                self.lab.connect_machine_to_link(name, link)
            all_machines[name] = m

        # Client machine for testing service reachability
        client = self.lab.new_machine("client", **{"image": _BASE_IMAGE})
        self.declare_machine(
            client.name,
            role=NodeRole.HOST,
            capabilities=("linux",),
            reachability_target=True,
        )
        self.lab.connect_machine_to_link("client", "A")
        all_machines["client"] = client

        # Dedicated HTTP endpoint for application-layer faults (separate from
        # the probe client so CPU-quota injects do not starve curl itself).
        # Pin NanoCpus at create time so recover can restore a non-zero quota
        # (Docker ignores NanoCpus:0 clears).
        web = self.lab.new_machine(
            "web", **{"image": nika_image("base"), "cpus": 1.0, "mem": "512m"}
        )
        self.declare_machine(
            web.name,
            role=NodeRole.SERVICE,
            capabilities=("linux",),
            service_type="web",
        )
        self.lab.connect_machine_to_link("web", "A")
        all_machines["web"] = web

        all_machines["controller"].create_file_from_path(
            str(Path(__file__).resolve().parent.parent / "utils" / "k8s_bootstrap.sh"),
            "/lab-bootstrap.sh",
        )

        # Load per-machine configuration directories and startup scripts
        for name, m in all_machines.items():
            machine_dir = os.path.join(cur_path, name)
            if os.path.isdir(machine_dir):
                m.copy_directory_from_path(machine_dir, "/")
            startup_file = os.path.join(cur_path, f"{name}.startup")
            if os.path.isfile(startup_file):
                self.lab.create_file_from_path(startup_file, f"{name}.startup")

        for command in static_http_commands(web, docroot="/var/www"):
            self.lab.fs.appendtext("web.startup", command + "\n")

        self._render_topology_files(all_machines)
        self.load_machines()

    def _render_topology_files(self, machines) -> None:
        if self.topo_size == "m":
            return
        root = Path(cur_path)
        hosts = "127.0.0.1 localhost\n::1 localhost\n" + "".join(
            f"{address} {name}\n"
            for name, address in {
                **self.topology.addresses,
                "client": "200.0.0.7",
                "web": "200.0.0.8",
                "llmd": "200.0.0.240",
            }.items()
        )
        for name, machine in machines.items():
            machine.create_file_from_string(hosts, "/etc/hosts")
            if name.startswith("worker"):
                startup = (
                    (root / "worker1.startup")
                    .read_text()
                    .replace("200.0.0.2", self.topology.addresses[name])
                )
                self.require_lab().create_file_from_string(startup, f"{name}.startup")
                machine.create_file_from_path(
                    str(root / "controller/etc/resolv.conf"), "/etc/resolv.conf"
                )
        controller = machines["controller"]
        self.require_lab().create_file_from_string(
            (root / "controller.startup")
            .read_text()
            .replace("200.0.0.1", self.topology.addresses["controller"]),
            "controller.startup",
        )
        for filename, replicas in zip(
            ("pd-03-epp.yaml", "pd-04-prefill.yaml", "pd-05-decode.yaml"),
            self.topology.replicas,
            strict=True,
        ):
            documents = list(
                yaml.safe_load_all((root / "controller/k8s" / filename).read_text())
            )
            for document in documents:
                if document["kind"] == "Deployment":
                    document["spec"]["replicas"] = replicas
            controller.create_file_from_string(
                yaml.safe_dump_all(documents, sort_keys=False), f"/k8s/{filename}"
            )

    def deploy(self):
        # Stage Helm and its charts only at deploy time: offline loads (task
        # catalog, RCA inventory) must not download them. BusyBox wget in the
        # controller cannot fetch HTTPS, so they come from the host cache.
        controller = self.require_lab().get_machine("controller")
        helm_bin = _ensure_helm_binary()
        controller.create_file_from_path(str(helm_bin), "/usr/local/bin/helm")
        chart_paths = ensure_helm_charts()
        gateway_images = {
            image.split("@")[0].split("/")[-1].split(":")[0]: image.split("/")[
                -1
            ].split(":", 1)[1]
            for image in self.K8S_WORKLOAD_IMAGES
            if image.startswith("cr.agentgateway.dev/")
        }
        controller.create_file_from_string(
            yaml.safe_dump(
                {
                    "controller": {"image": {"tag": gateway_images["controller"]}},
                    "proxy": {"image": {"tag": gateway_images["agentgateway"]}},
                    "inferenceExtension": {"enabled": True},
                    "image": {"pullPolicy": "Never"},
                }
            ),
            "/helm-charts/values.yaml",
        )
        for chart_path in chart_paths:
            controller.create_file_from_path(
                str(chart_path), f"/helm-charts/{chart_path.name}"
            )
        super().deploy()

    def load_machines(self):
        super().load_machines()
        self.kubernetes_nodes = self.machine_inventory.names_for_capability("k3s")

    def target_roles(self) -> dict[str, list[str]]:
        roles = super().target_roles()
        clients = [h for h in roles["hosts"] if "client" in h] or roles["hosts"]
        return {
            **roles,
            "hosts": clients,
            "host1_pool": clients,
            "attacker_pool": clients,
            "routers": roles["k8s_controllers"] or clients,
            "web": roles["web"] or clients,
            "controllers": roles["k8s_controllers"],
            "l2_endpoints": sorted(clients, key=lambda h: h != "client"),
        }

    def link_symptom_targets(self, node: str, intf: str) -> dict[str, str] | None:
        if intf != "eth0" or node not in self.topology.addresses:
            return None
        return {
            "observer_device": "client",
            "probe_dst_ip": self.topology.addresses[node],
        }

    def http_backend_request(self, url: str) -> dict[str, str]:
        """The user-facing inference request that depends on the gateway picker."""
        del url
        return {
            "method": "POST",
            "url": INFERENCE_CHAT_URL,
            "body": INFERENCE_CHAT_BODY,
            "content_type": "application/json",
            "success_contains": "choices",
        }

    def business_workload(self) -> BusinessWorkload:
        # The client app talks to the gateway VIP and syncs a dataset from the
        # web server; the in-cluster monitoring agents
        # (``controller/k8s/uptime-agent.yaml``) reach the gateway through
        # cluster DNS. The dataset transfers run from the web server to the
        # client, so a starved sender or receiver slows them.
        return BusinessWorkload(
            processes=(
                WorkloadProcess(
                    node="client",
                    app="api_client",
                    command="chat-app",
                    args=(
                        INFERENCE_CHAT_URL,
                        "--body",
                        INFERENCE_CHAT_BODY,
                        "--workers",
                        "2",
                        "--every",
                        "4-10",
                        "--seed",
                        "1",
                    ),  # fmt: skip
                ),
                WorkloadProcess(
                    node="client",
                    app="file_sync",
                    command="dataset-sync",
                    args=(
                        "http://200.0.0.8/dataset.bin",
                        "--pause",
                        "5-15",
                        "--seed",
                        "1",
                    ),  # fmt: skip
                ),
            ),
            exercises=(WorkloadExercise(BULK_DOWNLOAD, ("client",)),),
        )

    @classmethod
    def default_probe_path(cls, *, topo_size: str = "s", **deploy_kwargs) -> ProbePath:
        return ProbePath(
            src_host="client",
            dst_ip="200.0.0.8",
            http_url="http://200.0.0.8/",
            control_plane_host="controller",
            peer_host="web",
        )

    def k8s_cluster_capability(self):
        return _LlmdClusterAdapter()

    def web_tier_capability(self):
        return _LlmdWebTierAdapter()

    def startup_verify_lab(self) -> dict:
        from nika.net_env.llmd_lab.verify import verify_llmd_lab_startup

        return verify_llmd_lab_startup(
            self.get_runtime(), scenario_name=self.LAB_NAME, topo_size=self.topo_size
        )

    def verify_lab(self) -> dict:
        from nika.net_env.llmd_lab.verify import verify_llmd_lab

        return verify_llmd_lab(
            self.get_runtime(), scenario_name=self.LAB_NAME, topo_size=self.topo_size
        )

    def sync_client_hosts(self) -> None:
        from nika.net_env.llmd_lab.client_hosts import sync_llmd_client_hosts

        sync_llmd_client_hosts(self.get_runtime())


class _LlmdClusterAdapter:
    """KubernetesClusterCapability adapter for llmd_lab."""

    def network_policy_target(self) -> dict[str, str]:
        return {
            "namespace": "llm-d",
            "pod_selector": "gateway.networking.k8s.io/gateway-name=llm-d-gateway",
            "symptom_url": "http://llmd/v1/models",
            "control_url": "http://200.0.0.8/",
        }

    def default_arp_target_ip(self) -> str | None:
        # Star L2 lab has no default route; poison the HTTP peer.
        return "200.0.0.8"


class _LlmdWebTierAdapter:
    """WebTierCapability adapter for llmd_lab."""

    @property
    def managed_archive_catalog(self):
        return None

    def server_dns_name(self, host_name: str) -> str:
        return host_name

    def sender_contention_target(self, ctx, web_pool: list[str]) -> dict[str, str]:
        from nika.net_env.targets import prefer_named

        host = prefer_named(web_pool, "web", ctx.host0)
        client = "client" if "client" in ctx.host_pool else ctx.host0
        address = "200.0.0.8"
        return {
            "host_name": host,
            "client_host": client,
            "dst_ip": address,
            "small_url": f"http://{address}/small.bin",
            "large_url": f"http://{address}/large.bin",
            "cpu_quota": "0.05",
            "stress_cpus": "16",
            "duration": "3600",
        }

    def fill_sender_endpoints(self, params):
        return params

    def receiver_contention_target(self, ctx, params: dict[str, str]) -> dict[str, str]:
        del ctx
        return params

    def dos_target(self, ctx) -> dict[str, str]:
        from nika.net_env.targets import choice

        pools = ctx.roles
        controller_pool = pools.get("controllers") or []
        victim = choice(ctx.rng, controller_pool, ctx.host0)
        candidates = [
            host for host in (pools.get("attacker_pool") or ctx.hosts) if host != victim
        ]
        attacker = choice(ctx.rng, candidates, ctx.host0)
        return {"host_name": victim, "attacker_device": attacker}

    def rwnd_target(self, ctx) -> dict[str, str] | None:
        del ctx
        return None

    def tls_ca_pem(self) -> tuple[bytes, bytes] | None:
        return None
