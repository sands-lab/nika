"""Shared Service-spec base classes and oracle playbook builders for Kubernetes service-networking faults."""

from __future__ import annotations

import ipaddress
import re
import shlex
from collections.abc import Callable, Mapping
from typing import Any

from pydantic import Field

from nika.failures.support.kubernetes.base import K8sParams
from nika.failures.support.kubernetes.objects import DEFAULT_PROBE_NAMESPACE
from nika.failures.support.kubernetes.oracle_query import (
    oracle_port_mismatches,
    oracle_port_probe,
    oracle_service_query,
)
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    OracleStep,
    contains,
    kubectl,
    shell,
    tcp_connect_cmd,
)

DEFAULT_PROBE_SERVICE = "kubernetes"
METALLB_NAMESPACE = "metallb-system"


def _as_port(value: Any) -> int | None:
    """Return ``value`` as a port number, or ``None`` for named target ports."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class _ServiceTargetParams(K8sParams):
    service_name: str = Field(
        default="",
        description=(
            "Service to change; defaults to the first Ingress backend or "
            "InferencePool endpoint-picker Service."
        ),
    )
    namespace: str = Field(default="", description="Namespace of `service_name`.")


def clusterip_broken_oracle_playbook(
    control: str, cluster_nodes: list[str], params: Any
) -> OraclePlaybook:
    """Build the diagnostic oracle playbook for broken ClusterIP Service routing on a node."""
    node = params.node_name or control
    peer = next(
        (n for n in sorted(cluster_nodes) if n not in {node, control}),
        control,
    )
    if params.service_name:
        namespace = params.namespace or DEFAULT_PROBE_NAMESPACE
        service = params.service_name
        scope = f"Service {namespace}/{service}"
    else:
        namespace, service = DEFAULT_PROBE_NAMESPACE, DEFAULT_PROBE_SERVICE
        scope = "the Service CIDR"
    single_service = bool(params.service_name)

    def raw_rules(outputs: Mapping[str, str]) -> dict[str, Any]:
        match = re.search(r"^clusterip (\S+):\d+$", outputs.get("svc", ""), re.M)
        cluster_ip = match.group(1) if match else "VIP_UNKNOWN"
        return {
            "host_name": node,
            "command": f"echo clusterip {cluster_ip}; iptables -t raw -S 2>&1 "
            "| grep -E -- '-j DROP|^iptables' | head -20",
            "timeout": 15,
        }

    def drops_cluster_ip(output: str) -> bool:
        match = re.search(r"^clusterip (\S+)$", output, re.M)
        try:
            cluster_ip = ipaddress.ip_address(match.group(1)) if match else None
        except ValueError:
            return False
        if cluster_ip is None:
            return False
        chains: set[str] = set()
        for chain, dest in re.findall(
            r"^-A (PREROUTING|OUTPUT) -d (\S+) -j DROP$", output, re.M
        ):
            net = ipaddress.ip_network(dest, strict=False)
            # One Service: a host drop on its ClusterIP. Whole CIDR: a
            # wider drop that contains the probed ClusterIP.
            if cluster_ip in net and (net.prefixlen == 32) == single_service:
                chains.add(chain)
        return chains == {"PREROUTING", "OUTPUT"}

    def probe(host: str) -> Callable[[Mapping[str, str]], dict[str, Any]]:
        def args(outputs: Mapping[str, str]) -> dict[str, Any]:
            found = dict(
                re.findall(
                    r"^(clusterip|endpoint) (\S+)$", outputs.get("svc", ""), re.M
                )
            )
            commands = [
                f"echo {kind} {target} $({tcp_connect_cmd(*target.rsplit(':', 1))})"
                for kind, target in found.items()
                if ":" in target
            ]
            return {
                "host_name": host,
                "command": "; ".join(commands) or "echo NO_SERVICE",
                "timeout": 20,
            }

        return args

    return OraclePlaybook(
        finding=(
            f"Packet filter rules on {node} drop traffic to {scope} ahead of "
            "kube-proxy, so ClusterIP Services fail from that node while their "
            "endpoints, the Service objects, and the node itself stay healthy."
        ),
        steps=[
            kubectl(
                control,
                "get nodes --no-headers",
                "Check node health: the affected node is Ready.",
                contains(rf"^{node}\s+Ready\b", f"{node} is Ready"),
            ),
            shell(
                control,
                f"echo clusterip $(kubectl get svc {service} -n {namespace} "
                "-o jsonpath='{.spec.clusterIP}:{.spec.ports[0].port}'); "
                f"echo endpoint $(kubectl get endpointslices -n {namespace} "
                f"-l kubernetes.io/service-name={service} -o jsonpath="
                "'{.items[0].endpoints[0].addresses[0]}:{.items[0].ports[0].port}')",
                f"Read the {namespace}/{service} ClusterIP and its endpoint: the "
                "Service object and endpoints are intact.",
                contains(
                    r"^clusterip \S+:\d+$(?s:.*)^endpoint \S+:\d+$",
                    "the Service has a ClusterIP and an endpoint",
                ),
                timeout=30,
                save_as="svc",
            ),
            OracleStep(
                f"From {node}, open TCP to the ClusterIP and to its endpoint.",
                "exec_shell",
                probe(node),
                contains(
                    r"^clusterip \S+ NO_CONNECT$(?s:.*)^endpoint \S+ CONNECTED$",
                    "the ClusterIP fails while its endpoint accepts TCP",
                ),
                evidence=True,
                attempts=2,
            ),
            OracleStep(
                f"From {peer}, open the same ClusterIP: other nodes still reach it.",
                "exec_shell",
                probe(peer),
                contains(
                    r"^clusterip \S+ CONNECTED$",
                    "the ClusterIP works from another node",
                ),
                evidence=True,
            ),
            OracleStep(
                f"Inspect the raw-table packet filter on {node}, which runs before "
                "kube-proxy's Service DNAT.",
                "exec_shell",
                raw_rules,
                Check(
                    f"raw PREROUTING and OUTPUT drop {scope}, covering the probed "
                    "ClusterIP",
                    drops_cluster_ip,
                ),
                evidence=True,
            ),
        ],
    )


def service_target_port_oracle_playbook(control: str, params: Any) -> OraclePlaybook:
    """Build the diagnostic oracle playbook for a Service targetPort mismatch."""

    def probe(outputs):
        selected = oracle_port_probe(outputs.get("port_inventory", ""), params)
        if selected is None:
            raise ValueError("no matching Kubernetes Service with a Ready Pod to probe")
        svc, pod, target, served = selected
        ip = pod["status"]["podIP"]
        ref = f"{svc['metadata']['namespace']}/{svc['metadata']['name']}"
        named_target = next(
            (
                p["name"]
                for c in pod["spec"]["containers"]
                for p in c.get("ports", [])
                if p.get("containerPort") == target and p.get("name")
            ),
            None,
        )
        service_port_name = svc["spec"]["ports"][0].get("name")
        return {
            "host_name": control,
            "command": f"echo Service {shlex.quote(ref)} pod {ip} target {target} declared {served} "
            f"target_name={shlex.quote(named_target or 'unnamed')} service_port_name={shlex.quote(service_port_name or 'unnamed')}; "
            f"echo target $({tcp_connect_cmd(ip, target)}); "
            f"echo declared $({tcp_connect_cmd(ip, served)})",
            "timeout": 20,
        }

    return OraclePlaybook(
        finding="The Service selects Ready Pods but forwards to the wrong targetPort. The same Pods accept TCP on their declared application port.",
        steps=[
            shell(
                control,
                oracle_service_query("services,pods,endpointslices", params),
                "Compare Service target ports with selected Ready Pods and EndpointSlice ports.",
                Check(
                    "Ready endpoints use an undeclared port or a different named port than the Service's application port.",
                    lambda o: bool(oracle_port_mismatches(o, params)),
                ),
                evidence=True,
                attempts=12,
                save_as="port_inventory",
                timeout=30,
            ),
            OracleStep(
                "Connect to the same Pod on the Service targetPort and its application port.",
                "exec_shell",
                probe,
                Check(
                    "The application port accepts TCP. The targetPort either fails TCP or maps to another named listener, distinguishing port mismatch from readiness failure.",
                    lambda o: bool(
                        re.search(r"^declared CONNECTED$", o, re.M)
                        and not re.search(r" target (\d+) declared \1 ", o)
                        and (
                            re.search(r"^target NO_CONNECT$", o, re.M)
                            or (
                                (
                                    names := re.search(
                                        r"target_name=(\S+) service_port_name=(\S+)",
                                        o,
                                    )
                                )
                                and names[1] != "unnamed"
                                and names[2] != "unnamed"
                                and names[1] != names[2]
                            )
                        )
                    ),
                ),
                evidence=True,
                attempts=3,
            ),
        ],
    )
