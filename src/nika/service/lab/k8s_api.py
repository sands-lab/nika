"""Shared Kubernetes (k3s) control-plane API for Kathara scenarios."""

from __future__ import annotations

import base64
import hashlib
import json
import shlex
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Protocol

from nika.runtime.shared.execution import EXEC_TIMEOUT_MARKER
from nika.service.lab.protocols import CommandExecutor
from nika.utils.errors import NikaRuntimeError

KUBECONFIG_PATH: str = "/etc/rancher/k3s/k3s.yaml"
DEFAULT_SERVICE_CIDR: str = "10.43.0.0/16"
KUBECTL_TIMEOUT_SEC: float = 60
KUBECTL_EXEC_MARGIN_SEC: float = 15.0

# Neutral markers and a per-call stderr file: the command line shows in the
# node's process list and the file would outlive the call.
_RC_MARK = "__RC="
_ERR_MARK = "__ERR="


def _ns(namespace: str | None) -> str:
    return f" -n {shlex.quote(namespace)}" if namespace else ""


def _as_int(value: str, default: int = 0) -> int:
    text = (value or "").strip()
    if not text:
        return default
    try:
        return int(text)
    except ValueError:
        return default


class K8sCommandError(NikaRuntimeError, RuntimeError):
    """Raised when a ``kubectl`` invocation fails or returns unusable output."""


class K8sTimeoutError(K8sCommandError):
    """Raised when a ``kubectl`` invocation produced no exit-code marker."""


@dataclass(frozen=True)
class KubectlResult:
    """Outcome of a single ``kubectl`` invocation."""

    node: str
    command: str
    stdout: str
    stderr: str
    returncode: int

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def json(self) -> Any:
        try:
            return json.loads(self.stdout)
        except json.JSONDecodeError as exc:
            raise K8sCommandError(
                f"kubectl {self.command!r} on {self.node!r} returned non-JSON output: "
                f"{self.stdout[:200]!r}"
            ) from exc


class _KubernetesHost(CommandExecutor, Protocol):
    def get_host_ip(self, node: str, /) -> str | None: ...
    def write_file(self, node: str, path: str, content: str) -> str: ...


class K8sAPIMixin(_KubernetesHost):
    def kubectl(
        self,
        node: str,
        args: str,
        *,
        timeout: float | None = None,
        check: bool = True,
        kubeconfig: str = KUBECONFIG_PATH,
    ) -> KubectlResult:
        timeout = KUBECTL_TIMEOUT_SEC if timeout is None else timeout
        base = f"kubectl --kubeconfig={shlex.quote(kubeconfig)} --request-timeout={int(timeout)}s"
        command = (
            f"e=$(mktemp); {base} {args} 2>$e; "
            f"printf '\\n{_RC_MARK}%s\\n{_ERR_MARK}\\n' $?; cat $e; rm -f $e"
        )
        raw = self.exec_cmd(node, command, timeout=timeout + KUBECTL_EXEC_MARGIN_SEC)
        if raw.startswith(EXEC_TIMEOUT_MARKER) or _RC_MARK not in raw:
            raise K8sTimeoutError(
                f"kubectl {args!r} on {node!r} produced no exit-code marker "
                f"(timed out or shell unavailable): {raw[:200]!r}"
            )
        stdout, _, tail = raw.partition(_RC_MARK)
        rc_text, _, stderr = tail.partition(_ERR_MARK)
        result = KubectlResult(
            node=node,
            command=args,
            stdout=stdout.strip(),
            stderr=stderr.strip(),
            returncode=_as_int(rc_text, default=1),
        )
        if check and not result.ok:
            raise K8sCommandError(
                f"kubectl {args!r} on {node!r} failed with rc={result.returncode}: "
                f"{result.stderr or result.stdout}"
            )
        return result

    def kubectl_json(
        self, node: str, args: str, *, timeout: float | None = None
    ) -> Any:
        return self.kubectl(node, f"{args} -o json", timeout=timeout).json()

    def kubectl_jsonpath(
        self,
        node: str,
        target: str,
        jsonpath: str,
        *,
        namespace: str | None = None,
        timeout: float | None = None,
    ) -> str:
        args = f"get {target}{_ns(namespace)} -o jsonpath='{jsonpath}'"
        return self.kubectl(node, args, timeout=timeout).stdout

    def k8s_write_manifest(
        self, node: str, content: str, *, suffix: str = "yaml"
    ) -> str:
        digest = hashlib.sha1(content.encode()).hexdigest()[:10]
        path = f"/tmp/k8s-{digest}.{suffix}"
        self.write_file(node, path, content)
        return path

    def kubectl_apply_manifest(
        self, node: str, manifest: str, *, timeout: float | None = None
    ) -> KubectlResult:
        # The applied manifest is removed: a copy left in /tmp spells out the
        # object an injection created.
        path = self.k8s_write_manifest(node, manifest)
        try:
            return self.kubectl(node, f"apply -f {shlex.quote(path)}", timeout=timeout)
        finally:
            self.exec_cmd(node, f"rm -f {shlex.quote(path)}")

    def k8s_object_exists(
        self,
        node: str,
        kind: str,
        name: str,
        *,
        namespace: str | None = None,
    ) -> bool:
        result = self.kubectl(
            node, f"get {kind} {name}{_ns(namespace)} --no-headers", check=False
        )
        return result.ok

    def k8s_nodes(self, node: str) -> list[dict[str, Any]]:
        payload = self.kubectl_json(node, "get nodes")
        nodes: list[dict[str, Any]] = []
        for item in payload.get("items", []):
            status = item.get("status", {})
            conditions = {
                cond.get("type"): cond.get("status")
                for cond in status.get("conditions", [])
            }
            internal_ip = next(
                (
                    addr.get("address")
                    for addr in status.get("addresses", [])
                    if addr.get("type") == "InternalIP"
                ),
                None,
            )
            nodes.append(
                {
                    "name": item.get("metadata", {}).get("name", ""),
                    "ready": conditions.get("Ready") == "True",
                    "schedulable": not item.get("spec", {}).get("unschedulable", False),
                    "internal_ip": internal_ip,
                }
            )
        return nodes

    def k8s_node_names(self, node: str) -> list[str]:
        return [entry["name"] for entry in self.k8s_nodes(node) if entry["name"]]

    def k8s_get_object(
        self,
        node: str,
        kind: str,
        name: str,
        *,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        return self.kubectl_json(node, f"get {kind} {name}{_ns(namespace)}")

    def k8s_pods(
        self,
        node: str,
        *,
        namespace: str | None = None,
        selector: str | None = None,
        field_selector: str | None = None,
        all_namespaces: bool = False,
    ) -> list[dict[str, Any]]:
        scope = " -A" if all_namespaces else _ns(namespace)
        args = f"get pods{scope}"
        if selector:
            args += f" -l {shlex.quote(selector)}"
        if field_selector:
            args += f" --field-selector {shlex.quote(field_selector)}"
        payload = self.kubectl_json(node, args)
        pods: list[dict[str, Any]] = []
        for item in payload.get("items", []):
            status = item.get("status", {})
            container_statuses = status.get("containerStatuses", []) or []
            containers = item.get("spec", {}).get("containers", []) or []
            pods.append(
                {
                    "name": item.get("metadata", {}).get("name", ""),
                    "namespace": item.get("metadata", {}).get("namespace", ""),
                    "phase": status.get("phase", ""),
                    "ready": bool(container_statuses)
                    and all(cs.get("ready") for cs in container_statuses),
                    "node": item.get("spec", {}).get("nodeName", ""),
                    "restarts": sum(
                        int(cs.get("restartCount", 0)) for cs in container_statuses
                    ),
                    "images": [c.get("image", "") for c in containers],
                }
            )
        return pods

    def k8s_service_endpoint_addresses(
        self, node: str, service: str, *, namespace: str
    ) -> list[str]:
        args = (
            f"get endpointslice{_ns(namespace)} "
            f"-l {shlex.quote(f'kubernetes.io/service-name={service}')}"
        )
        payload = self.kubectl_json(node, args)
        addresses: list[str] = []
        for slice_item in payload.get("items", []):
            for endpoint in slice_item.get("endpoints", []) or []:
                conditions = endpoint.get("conditions", {}) or {}
                if not conditions.get("ready", True):
                    continue
                for address in endpoint.get("addresses", []) or []:
                    if address not in addresses:
                        addresses.append(address)
        return addresses

    def k8s_service_cluster_ip(self, node: str, service: str, *, namespace: str) -> str:
        cluster_ip = self.kubectl_jsonpath(
            node, f"service/{service}", "{.spec.clusterIP}", namespace=namespace
        ).strip()
        return "" if cluster_ip in ("", "None") else cluster_ip

    def k8s_service_cidr(self, node: str) -> str:
        """Return the cluster Service CIDR (k3s default ``10.43.0.0/16``)."""
        # Prefer an explicit override written by lab startup when present.
        raw = self.exec_cmd(
            node,
            "cat /var/lib/rancher/k3s/server/db/ip-config.json 2>/dev/null || true",
        ).strip()
        if raw:
            try:
                payload = json.loads(raw)
                cidr = payload.get("serviceCIDR") or payload.get("service-cidr")
                if cidr:
                    return str(cidr)
            except json.JSONDecodeError:
                # A partial file during startup cannot supply a CIDR override.
                pass
        return DEFAULT_SERVICE_CIDR

    def k8s_service_ports(
        self, node: str, service: str, *, namespace: str
    ) -> list[dict[str, Any]]:
        payload = self.k8s_get_object(node, "service", service, namespace=namespace)
        ports: list[dict[str, Any]] = []
        for entry in payload.get("spec", {}).get("ports", []) or []:
            ports.append(
                {
                    "name": entry.get("name", ""),
                    "port": entry.get("port"),
                    "target_port": entry.get("targetPort", entry.get("port")),
                    "protocol": entry.get("protocol", "TCP"),
                }
            )
        return ports

    def k8s_node_map(
        self,
        node: str,
        *,
        devices: Iterable[str] | None = None,
    ) -> dict[str, str]:
        cached = getattr(self, "_k8s_node_map_cache", None)
        device_list = sorted(devices or [])
        if cached is not None and cached.get("devices") == device_list:
            return dict(cached["mapping"])

        cluster_nodes = self.k8s_nodes(node)
        by_name = {entry["name"]: entry for entry in cluster_nodes}
        by_ip = {
            entry["internal_ip"]: entry["name"]
            for entry in cluster_nodes
            if entry.get("internal_ip")
        }

        mapping: dict[str, str] = {}
        for device in device_list or list(by_name):
            if device in by_name:
                mapping[device] = device
                continue
            hostname = self.exec_cmd(device, "hostname").strip()
            if hostname in by_name:
                mapping[device] = hostname
                continue
            address = self.get_host_ip(device)
            if address and address in by_ip:
                mapping[device] = by_ip[address]

        self._k8s_node_map_cache = {"devices": device_list, "mapping": dict(mapping)}
        return mapping

    def k8s_node_for_device(
        self,
        node: str,
        device: str,
        *,
        devices: Iterable[str] | None = None,
    ) -> str:
        mapping = self.k8s_node_map(node, devices=devices or [device])
        if device not in mapping:
            raise K8sCommandError(
                f"Device {device!r} does not map to any Kubernetes node "
                f"(known nodes: {sorted(self.k8s_node_names(node))})"
            )
        return mapping[device]

    def k8s_device_for_node(
        self,
        node: str,
        k8s_node: str,
        *,
        devices: Iterable[str] | None = None,
    ) -> str:
        mapping = self.k8s_node_map(node, devices=devices)
        for device, name in mapping.items():
            if name == k8s_node:
                return device
        return k8s_node

    def k8s_pick_workload_pod(self, node: str) -> tuple[str, str] | None:
        """Pick a Running application pod (not CoreDNS / system add-ons)."""
        skip_ns = {
            "kube-system",
            "metallb-system",
            "ingress-nginx",
            "agentgateway-system",
        }
        preferred_ns = ("word-ns", "weather-ns", "llm-d")
        pods = self.k8s_pods(
            node, all_namespaces=True, field_selector="status.phase=Running"
        )
        ranked: list[tuple[str, str]] = []
        for pod in pods:
            ns = pod.get("namespace") or ""
            name = pod.get("name") or ""
            if ns in skip_ns or not name:
                continue
            lowered = name.lower()
            if "coredns" in lowered or "kube-dns" in lowered:
                continue
            ranked.append((ns, name))
        ranked.sort(
            key=lambda item: (
                preferred_ns.index(item[0]) if item[0] in preferred_ns else 99
            )
        )
        return ranked[0] if ranked else None

    def k8s_pod_dns_ok(
        self,
        node: str,
        query: str = "kubernetes.default.svc.cluster.local",
    ) -> bool | None:
        """True when a workload pod resolves ``query`` via cluster DNS."""
        picked = self.k8s_pick_workload_pod(node)
        if picked is None:
            return None
        ns, name = picked
        py_src = (
            "import socket\n"
            "socket.setdefaulttimeout(5)\n"
            f"r=socket.getaddrinfo({query!r}, None)\n"
            "print('name:', r[0][4][0])\n"
        )
        py_b64 = base64.b64encode(py_src.encode()).decode("ascii")
        py_payload = f'exec(__import__("base64").b64decode("{py_b64}"))'
        containers = self.kubectl(
            node,
            f"get pod {shlex.quote(name)}{_ns(ns)} "
            "-o jsonpath='{.spec.containers[*].name}'",
            check=False,
            timeout=20,
        ).stdout.split()
        if not containers:
            containers = [""]
        commands = (
            f"nslookup {shlex.quote(query)}",
            f"getent hosts {shlex.quote(query)}",
            f"python3 -c {shlex.quote(py_payload)}",
            f"python -c {shlex.quote(py_payload)}",
        )
        for container in containers:
            cflag = f" -c {shlex.quote(container)}" if container else ""
            prefix = f"exec {_ns(ns).strip()} {shlex.quote(name)}{cflag} -- "
            for cmd in commands:
                try:
                    result = self.kubectl(node, prefix + cmd, check=False, timeout=20)
                except K8sTimeoutError:
                    # Isolated DNS makes resolvers block until the exec budget
                    # expires; that hang is the outage signal.
                    return False
                output = f"{result.stdout}\n{result.stderr}"
                combined = output.lower()
                missing = any(
                    token in combined
                    for token in (
                        "executable file not found",
                        "command not found",
                        "no such file or directory",
                    )
                )
                if missing:
                    continue
                parsed = _dns_lookup_ok(output, query)
                if parsed is not None:
                    return parsed
        return None

    def k8s_host_dns_ok(
        self,
        node: str,
        server: str,
        query: str = "kubernetes.default.svc.cluster.local",
    ) -> bool:
        """True when ``node`` resolves ``query`` via DNS server ``server``."""
        cmd = (
            f"nslookup {shlex.quote(query)} {shlex.quote(server)} 2>/dev/null || "
            f"busybox nslookup {shlex.quote(query)} {shlex.quote(server)} "
            "2>/dev/null || true"
        )
        raw = self.exec_cmd(node, cmd, timeout=12) or ""
        if raw.startswith(EXEC_TIMEOUT_MARKER):
            return False
        return bool(_dns_lookup_ok(raw, query))


def _dns_lookup_ok(output: str, query: str) -> bool | None:
    lowered = output.lower()
    if any(
        token in lowered
        for token in (
            "can't find",
            "can't resolve",
            "nxdomain",
            "no servers could be reached",
            "timed out",
            "connection timed out",
            "name or service not known",
            "temporary failure in name resolution",
        )
    ):
        return False
    if "name:" in lowered or "has address" in lowered:
        return True
    host = query.lower().rstrip(".")
    for line in lowered.splitlines():
        parts = line.split()
        if len(parts) >= 2 and host in parts[1:] and parts[0].count(".") == 3:
            return True
    return None
