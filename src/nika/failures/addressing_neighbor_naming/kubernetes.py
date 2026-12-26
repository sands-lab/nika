"""Kubernetes service-networking and naming faults."""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping
from typing import Any, ClassVar

from pydantic import Field

from nika.failures.base import (
    CustomProbes,
    FailureDomain,
)
from nika.failures.rca import UnresolvedRootCauseError, node_resource
from nika.failures.support.benchmark_targets import (
    k8s_control_node,
)
from nika.failures.support.kubernetes.base import K8sFailure, K8sParams
from nika.failures.support.kubernetes.node_filter import (
    DropSpec,
    NodeFilter,
    NodeFilterError,
)
from nika.failures.support.oracle import (
    OraclePlaybook,
    OracleStep,
    contains,
    shell,
    tcp_connect_cmd,
)
from nika.utils.logger import system_logger

logger = system_logger

#: Probed when the fault blocks the whole Service CIDR: the ``kubernetes``
#: Service exists in every cluster and its endpoint is the apiserver, so the
#: "ClusterIP fails / direct address works" contrast can be checked in any lab.

#: CoreDNS in k3s: Deployment ``coredns`` behind Service ``kube-dns``.
DNS_SERVICE = "kube-dns"
DNS_NAMESPACE = "kube-system"
DNS_SELECTOR = "k8s-app=kube-dns"
DNS_PORT = 53
DNS_PROTOCOLS = ("udp", "tcp")
#: CoreDNS metrics port: left reachable on purpose, so verification can show
#: that the CoreDNS pod is up and routable while only DNS itself is cut.
DNS_METRICS_PORT = 9153
DNS_PROBE_NAME = "kubernetes.default.svc.cluster.local"
_IPV4 = r"\d+\.\d+\.\d+\.\d+"


def _first_ipv4(text: str, *, line: bool = False) -> str | None:
    """First IPv4 address in *text* (alone on its line when *line*)."""
    pattern = rf"^({_IPV4})\s*$" if line else rf"\b({_IPV4})\b"
    match = re.search(pattern, text, re.M)
    return match.group(1) if match else None


class CoreDNSIsolationParams(K8sParams):
    """Parameters for isolating CoreDNS from the rest of the cluster."""

    node_name: str = Field(
        default="",
        description=(
            "Device to filter DNS traffic on. Defaults to every node hosting a "
            "CoreDNS pod, which isolates CoreDNS cluster-wide; naming another "
            "node instead cuts DNS only for the pods scheduled there. Benchmark "
            "cases name the node, so the faulty device is known without a cluster."
        ),
    )
    dns_service: str = Field(
        default=DNS_SERVICE, description="DNS Service name (k3s uses `kube-dns`)."
    )
    dns_namespace: str = Field(
        default=DNS_NAMESPACE, description="Namespace holding the DNS Service."
    )
    dns_selector: str = Field(
        default=DNS_SELECTOR, description="Label selector matching the CoreDNS pods."
    )
    dns_port: int = Field(default=DNS_PORT, description="DNS port to drop.")
    include_pod_ips: bool = Field(
        default=True,
        description=(
            "Also drop DNS traffic addressed to the CoreDNS pod IPs. Required for a "
            "cluster-wide outage: queries from other nodes are DNAT-ed to the pod IP "
            "before they arrive, so a VIP-only rule would not match them."
        ),
    )
    symptom_host: str = Field(
        default="",
        description=(
            "Cluster node used to probe name resolution. Empty keeps the scenario "
            "default probe host (the external client does not use CoreDNS)."
        ),
    )


class CoreDNSIsolation(K8sFailure):
    failure_domain = FailureDomain.ADDRESSING_NEIGHBOR_NAMING
    symptom_probe = "custom"
    symptom_class = "isolation"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.addressing_neighbor_naming import k8s_dns_probes as probes

        return CustomProbes(
            baseline=probes.coredns_baseline, symptom=probes.coredns_isolated
        )

    root_cause_name = "k8s_coredns_isolated"
    description = "Path to cluster DNS (CoreDNS) is isolated/blocked."
    symptom_desc = (
        "Applications cannot resolve Kubernetes service names such as "
        "*.svc.cluster.local and report DNS timeouts, while communication by IP "
        "address keeps working. The CoreDNS pods are Running and Ready and the DNS "
        "Service still lists its endpoints."
    )
    TAGS: ClassVar[list[str]] = ["kubernetes", "k3s", "coredns"]

    Params = CoreDNSIsolationParams

    BENCHMARK_TARGETS = "canonical"

    @classmethod
    def benchmark_inject_params(cls, ctx):
        k8s_nodes = ctx.roles.get("k8s_nodes") or []
        control = k8s_control_node(ctx)
        # The labs place CoreDNS on the control plane, so filtering DNS there
        # takes the whole cluster's name resolution down. The faulty device is
        # the node holding the drop rules, named so ground truth needs no cluster.
        workers = sorted(node for node in k8s_nodes if node != control)
        return {
            "control_node": control,
            "node_name": control,
            "symptom_host": workers[0] if workers else control,
        }

    def __init__(self, scenario_name: str | None = None, **kwargs: Any) -> None:
        super().__init__(scenario_name, **kwargs)
        self.target_devices: list[str] = []
        self.blocked_specs: list[str] = []

    def _dns_pod_nodes(self, params: CoreDNSIsolationParams, k8s: Any) -> list[str]:
        control = self.control_node(params)
        pods = k8s.k8s_pods(
            control, namespace=params.dns_namespace, selector=params.dns_selector
        )
        cluster_nodes = self.cluster_nodes()
        devices: list[str] = []
        for pod in pods:
            k8s_node = pod.get("node") or ""
            if not k8s_node:
                continue
            device = k8s.k8s_device_for_node(control, k8s_node, devices=cluster_nodes)
            if device not in devices:
                devices.append(device)
        return devices

    def _target_devices(self, params: CoreDNSIsolationParams, k8s: Any) -> list[str]:
        if params.node_name:
            self.target_devices = [params.node_name]
            return self.target_devices
        if not self.target_devices:
            devices = self._dns_pod_nodes(params, k8s)
            if not devices:
                raise ValueError(
                    f"{type(self).__name__} found no running CoreDNS pods matching "
                    f"{params.dns_selector!r} in namespace {params.dns_namespace!r}; "
                    "cannot isolate DNS."
                )
            self.target_devices = sorted(devices)
        return self.target_devices

    def _dns_destinations(
        self, params: CoreDNSIsolationParams, k8s: Any
    ) -> dict[str, Any]:
        control = self.control_node(params)
        cluster_ip = k8s.k8s_service_cluster_ip(
            control, params.dns_service, namespace=params.dns_namespace
        )
        if not cluster_ip:
            raise ValueError(
                f"Service {params.dns_namespace}/{params.dns_service} has no "
                "ClusterIP; cannot isolate DNS."
            )
        pod_ips: list[str] = []
        if params.include_pod_ips:
            pod_ips = k8s.k8s_service_endpoint_addresses(
                control, params.dns_service, namespace=params.dns_namespace
            )
        return {"cluster_ip": cluster_ip, "pod_ips": pod_ips}

    @staticmethod
    def _drop_specs(
        params: CoreDNSIsolationParams, destinations: dict[str, Any]
    ) -> list[DropSpec]:
        addresses = [destinations["cluster_ip"], *destinations["pod_ips"]]
        return [
            DropSpec(address, protocol=protocol, port=params.dns_port)
            for address in addresses
            for protocol in DNS_PROTOCOLS
        ]

    def _probe_device(self) -> str:
        targets = set(self.target_devices)
        for node in sorted(self.cluster_nodes()):
            if node not in targets:
                return node
        return self.target_devices[0]

    def root_cause_resources(self, params: CoreDNSIsolationParams):
        # The fault is the filter rules, which live on the node(s) they were
        # installed on; the Service and CoreDNS pods are unchanged.
        # Offline ground truth skips __init__, so target_devices may be unset.
        devices = (
            [params.node_name]
            if params.node_name
            else getattr(self, "target_devices", [])
        )
        if not devices:
            raise UnresolvedRootCauseError(
                "k8s_coredns_isolated needs node_name to name the device that "
                "holds the DNS drop rules before injection."
            )
        return [node_resource(device) for device in devices]

    def oracle_playbook(self, params: CoreDNSIsolationParams) -> OraclePlaybook:
        control = self.control_node(params)
        target = params.node_name or control
        probe = params.symptom_host or next(
            (node for node in sorted(self.cluster_nodes()) if node != target), target
        )
        ns, port = params.dns_namespace, params.dns_port

        def dns_query(outputs: Mapping[str, str]) -> dict[str, Any]:
            vip = _first_ipv4(outputs.get("dns_vip", ""), line=True)
            # Without a parsed ClusterIP there is nothing to query; a lookup
            # against a bogus server would time out and fake the symptom.
            command = (
                f"nslookup -timeout=3 {DNS_PROBE_NAME} {vip} 2>&1 | tail -4"
                if vip
                else "echo VIP_UNKNOWN"
            )
            return {"host_name": probe, "command": command, "timeout": 20}

        def metrics_probe(outputs: Mapping[str, str]) -> dict[str, Any]:
            pod_ip = _first_ipv4(outputs.get("dns_pods", "").partition("Running")[2])
            command = (
                tcp_connect_cmd(pod_ip, DNS_METRICS_PORT)
                if pod_ip
                else "echo POD_IP_UNKNOWN"
            )
            return {"host_name": probe, "command": command, "timeout": 15}

        return OraclePlaybook(
            finding=(
                f"Packet filter rules on {target} drop DNS (port {port}) to the "
                f"{ns}/{params.dns_service} Service and the CoreDNS pods, so cluster "
                "name resolution times out while CoreDNS itself is healthy."
            ),
            steps=[
                shell(
                    control,
                    f"kubectl get pods -n {ns} -l {shlex.quote(params.dns_selector)} "
                    "-o wide --no-headers 2>&1 | head -10",
                    "Check that the CoreDNS pods are Running and Ready, and where they run.",
                    contains(
                        r"\b1/1\s+Running\b", "CoreDNS pods are Running and Ready"
                    ),
                    evidence=True,
                    timeout=30,
                    save_as="dns_pods",
                ),
                shell(
                    control,
                    f"kubectl get svc {params.dns_service} -n {ns} "
                    "-o jsonpath='{.spec.clusterIP}'; echo; "
                    f"kubectl get endpointslices -n {ns} "
                    f"-l kubernetes.io/service-name={params.dns_service} --no-headers",
                    "Read the DNS Service ClusterIP and confirm it still lists endpoints.",
                    contains(rf"^{_IPV4}\s*$", "the DNS Service has a ClusterIP"),
                    timeout=30,
                    save_as="dns_vip",
                ),
                OracleStep(
                    f"Resolve a Service name from {probe} through the cluster DNS Service.",
                    "exec_shell",
                    dns_query,
                    contains(
                        r"timed out|no servers could be reached",
                        "the DNS query times out",
                    ),
                    evidence=True,
                    attempts=2,
                ),
                OracleStep(
                    f"Open TCP to the CoreDNS pod's metrics port from {probe}: the pod "
                    "itself stays reachable by IP.",
                    "exec_shell",
                    metrics_probe,
                    contains(r"^CONNECTED$", "the CoreDNS pod accepts TCP on 9153"),
                    evidence=True,
                ),
                shell(
                    target,
                    "iptables-save 2>/dev/null | grep -E -- "
                    f"'--dport {port} .*-j (DROP|REJECT)' | head -20",
                    f"Inspect the packet filter on {target}, the node hosting CoreDNS.",
                    contains(
                        rf"-p (udp|tcp) .*--dport {port} -j (DROP|REJECT)",
                        f"iptables drops DNS port {port}",
                    ),
                    evidence=True,
                ),
            ],
        )

    def inject_fault(self, params: CoreDNSIsolationParams) -> None:
        k8s = self.runtime.lab_api
        devices = self._target_devices(params, k8s)
        destinations = self._dns_destinations(params, k8s)
        specs = self._drop_specs(params, destinations)

        self.k8s_namespace = params.dns_namespace
        self.record_k8s_object(
            "Service", params.dns_service, namespace=params.dns_namespace
        )
        self.blocked_specs = [spec.describe() for spec in specs]

        self._recovery_filters = []
        for device in devices:
            node_filter = NodeFilter(self.runtime, device)
            self._recovery_filters.append(node_filter)
            for spec in specs:
                node_filter.block(spec)

        logger.info(
            f"Isolated CoreDNS on {', '.join(devices)} using iptables: "
            f"dropped {'/'.join(DNS_PROTOCOLS)} port {params.dns_port} to "
            f"{destinations['cluster_ip']} and pod IPs "
            f"{destinations['pod_ips'] or ['<none>']}. Name resolution fails while "
            "IP connectivity and the CoreDNS pods themselves stay healthy."
        )

    def recover_fault(self, params: CoreDNSIsolationParams) -> dict:
        filters = getattr(self, "_recovery_filters", None)
        if filters is None:
            return {"verified": False, "details": {"error": "injection_state_missing"}}
        removed = [node_filter.recover() for node_filter in reversed(filters)]
        return {
            "verified": all(removed),
            "details": {"owned_rules_removed": all(removed)},
        }

    def verify_fault(self, params: CoreDNSIsolationParams) -> dict:
        k8s = self.runtime.lab_api
        control = self.control_node(params)
        devices = self._target_devices(params, k8s)

        def evaluate() -> tuple[bool, dict[str, Any]]:
            destinations = self._dns_destinations(params, k8s)
            specs = self._drop_specs(params, destinations)

            per_device: dict[str, Any] = {}
            rules_installed = True
            for device in devices:
                node_filter = NodeFilter(self.runtime, device)
                unfiltered = [
                    f"{spec.describe()}:{chain}"
                    for spec in specs
                    for chain, present in node_filter.blocked_spec(spec).items()
                    if not present
                ]
                per_device[device] = {
                    "unfiltered": unfiltered,
                }
                rules_installed = rules_installed and not unfiltered

            # Contrast from an unfiltered node: DNS must fail while the CoreDNS
            # pod stays reachable on its metrics port.
            probe_device = self._probe_device()
            probe = NodeFilter(self.runtime, probe_device)
            pod_ips = destinations["pod_ips"]
            dns_reachable = probe.tcp_reachable(
                destinations["cluster_ip"], params.dns_port
            )
            metrics_reachable = (
                probe.tcp_reachable(pod_ips[0], DNS_METRICS_PORT) if pod_ips else None
            )

            # CoreDNS must look healthy: the fault is isolation, not a crash.
            dns_pods = k8s.k8s_pods(
                control, namespace=params.dns_namespace, selector=params.dns_selector
            )
            pods_ready = bool(dns_pods) and all(pod["ready"] for pod in dns_pods)
            workload_dns_ok = k8s.k8s_pod_dns_ok(control)
            if workload_dns_ok is None:
                # Distroless llm-d images cannot nslookup; probe from the
                # CoreDNS node so the OUTPUT drop is on-path.
                workload_dns_ok = k8s.k8s_host_dns_ok(
                    devices[0], destinations["cluster_ip"]
                )

            details: dict[str, Any] = {
                "target_devices": devices,
                "probe_device": probe_device,
                "dns_service": f"{params.dns_namespace}/{params.dns_service}",
                "dns_cluster_ip": destinations["cluster_ip"],
                "dns_pod_ips": pod_ips,
                "dns_port": params.dns_port,
                "blocked_specs": [spec.describe() for spec in specs],
                "devices": per_device,
                "dns_port_reachable": dns_reachable,
                "coredns_metrics_reachable": metrics_reachable,
                "coredns_pods_ready": pods_ready,
                "coredns_pod_count": len(dns_pods),
                "workload_dns_ok": workload_dns_ok,
            }

            verified = rules_installed and pods_ready and workload_dns_ok is False
            return verified, details

        def check() -> tuple[bool, dict[str, Any]]:
            try:
                return evaluate()
            except NodeFilterError as exc:
                return False, {"target_devices": devices, "error": str(exc)}

        return self.poll_verify(check)

    def recheck_artifact(self, params: CoreDNSIsolationParams) -> dict:
        """Re-read the DNS drop rules. Does not query DNS or open a TCP port."""
        k8s = self.runtime.lab_api
        devices = self._target_devices(params, k8s)
        destinations = self._dns_destinations(params, k8s)
        specs = self._drop_specs(params, destinations)
        unfiltered: list[str] = []
        for device in devices:
            node_filter = NodeFilter(self.runtime, device)
            unfiltered.extend(
                f"{device}:{spec.describe()}:{chain}"
                for spec in specs
                for chain, installed in node_filter.blocked_spec(spec).items()
                if not installed
            )
        present = not unfiltered
        return {
            "present": present,
            "fault": self.root_cause_name,
            "scope": "artifact",
            "evidence": {
                "target_devices": devices,
                "unfiltered": unfiltered,
            },
            "error": None if present else "fault artifact absent",
        }
