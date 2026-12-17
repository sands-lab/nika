"""Kubernetes Service, LoadBalancer, and Ingress symptom probes (test-path only)."""

from __future__ import annotations

from typing import Any

from nika.failures.support.kubernetes.node_filter import NodeFilter
from nika.failures.support.kubernetes.objects import ingress_backends
from nika.failures.support.kubernetes.probes import (
    DNS_LOOKUPS,
    answered,
    cluster_dns,
    dns_lookups,
    http_code,
    k8s_client,
    service_failure,
    verify_when_ready,
    wait_for,
)
from nika.probes.results import build_verify_result
from nika.service.lab.k8s_api import K8sCommandError


def _clusterip_sample(failure: Any, params: Any) -> dict[str, Any]:
    if params.service_name:
        return {"error": "single_service_mode_has_no_dns_probe"}
    target = failure._target_device(params)
    peer = next((n for n in sorted(failure.cluster_nodes()) if n != target), None)
    dns = cluster_dns(failure, params)
    if not dns["cluster_ip"] or not dns["pod_ips"] or peer is None:
        return {"error": "no_cluster_dns_probe", **dns, "peer": peer}
    return {
        "node": target,
        "peer": peer,
        **dns,
        "node_via_cluster_ip": dns_lookups(failure, target, dns["cluster_ip"]),
        "node_via_pod_ip": dns_lookups(failure, target, dns["pod_ips"][0]),
        "peer_via_cluster_ip": dns_lookups(failure, peer, dns["cluster_ip"]),
        "lookups": DNS_LOOKUPS,
    }


def clusterip_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    try:
        sample = _clusterip_sample(failure, params)
    except K8sCommandError as exc:
        return False, {"error": str(exc)}
    healthy = "error" not in sample and all(
        sample[key] == DNS_LOOKUPS
        for key in ("node_via_cluster_ip", "node_via_pod_ip", "peer_via_cluster_ip")
    )
    return healthy, sample


def clusterip_broken(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The node cannot use a Service VIP; its backend and other nodes still can."""
    try:
        sample = _clusterip_sample(failure, params)
    except K8sCommandError as exc:
        return False, {"error": str(exc)}
    if "error" in sample:
        return False, sample
    control_ok = (
        sample["node_via_pod_ip"] == DNS_LOOKUPS
        and sample["peer_via_cluster_ip"] == DNS_LOOKUPS
    )
    verified = sample["node_via_cluster_ip"] == 0 and control_ok
    return verified, build_verify_result(
        failure, verified, {**sample, "control_ok": control_ok}
    )


def _selector_sample(failure: Any) -> dict[str, Any]:
    k8s = failure.runtime.lab_api
    control = failure.control_node()
    namespace, name = (failure.service_ref or "/").split("/", 1)
    endpoints = k8s.k8s_service_endpoint_addresses(control, name, namespace=namespace)
    original = getattr(failure, "_original", None) or {}
    selector = ((original.get("spec") or {}).get("selector") or {}) if original else {}
    selector_s = ",".join(f"{key}={value}" for key, value in sorted(selector.items()))
    pods = (
        k8s.k8s_pods(control, namespace=namespace, selector=selector_s)
        if selector_s
        else []
    )
    return {
        "endpoints": sorted(endpoints),
        "pods": len(pods),
        "pods_ready": bool(pods)
        and all(pod.get("ready") and pod.get("phase") == "Running" for pod in pods),
    }


def selector_broken(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The Service has no endpoints; its URL fails; the original Pods stay Ready."""

    def observe():
        sample = _selector_sample(failure)
        return not sample["endpoints"] and sample["pods_ready"], sample

    return service_failure(failure, observe)


def _load_balancer_ips(failure: Any) -> list[str]:
    k8s = failure.runtime.lab_api
    items = k8s.kubectl_json(failure.control_node(), "get services -A").get("items", [])
    return sorted(
        ingress["ip"]
        for item in items
        if item["spec"].get("type") == "LoadBalancer"
        for ingress in (
            item.get("status", {}).get("loadBalancer", {}).get("ingress") or []
        )
        if ingress.get("ip")
    )


def _vip_reachable(failure: Any, client: str, ip: str) -> bool:
    # Any HTTP status, even 404, means the address answered.
    return http_code(failure, client, f"http://{ip}/") != "000"


def lb_advertisement_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Every LoadBalancer IP answers the external client."""
    client = k8s_client(failure)
    ips = _load_balancer_ips(failure)
    reachable = {ip: _vip_reachable(failure, client, ip) for ip in ips}
    failure._audit_lb_ips = ips
    return bool(ips) and all(reachable.values()), {
        "client": client,
        "reachable": reachable,
    }


def _flush_neighbors(failure: Any, client: str, ips: list[str]) -> None:
    """Drop cached neighbor entries so the next probe needs a fresh ARP/ND."""
    for ip in ips:
        failure.runtime.exec(client, f"ip neigh flush to {ip}", timeout=10)


def lb_advertisement_withdrawn(
    failure: Any, params: Any
) -> tuple[bool, dict[str, Any]]:
    """The LoadBalancer IPs keep their assignment but stop answering outside clients."""
    client = k8s_client(failure)
    baseline = getattr(failure, "_audit_lb_ips", None) or []

    def check():
        _flush_neighbors(failure, client, baseline)
        ips = _load_balancer_ips(failure)
        reachable = {ip: _vip_reachable(failure, client, ip) for ip in baseline}
        ok = (
            bool(baseline) and set(baseline) <= set(ips) and not any(reachable.values())
        )
        return ok, {"client": client, "assigned": ips, "reachable": reachable}

    return verify_when_ready(failure, check)


def ingress_class_sample(failure: Any) -> dict[str, Any]:
    k8s = failure.runtime.lab_api
    control = failure.control_node()
    client = k8s_client(failure)
    routes = ingress_backends(k8s, control)
    codes = {
        f"http://{host}{path}": http_code(failure, client, f"http://{host}{path}")
        for _, _, host, path in routes
    }
    backends = {}
    for namespace, name in sorted({(ns, svc) for ns, svc, _, _ in routes}):
        service = k8s.kubectl_json(control, f"get service {name} -n {namespace}")
        endpoints = k8s.k8s_service_endpoint_addresses(
            control, name, namespace=namespace
        )
        ip = service["spec"]["clusterIP"]
        port = service["spec"]["ports"][0]["port"]
        backends[f"{namespace}/{name}"] = {
            "endpoints": sorted(endpoints),
            "service_spec": service["spec"],
            "reachable": NodeFilter(failure.runtime, control).tcp_reachable(ip, port),
        }
    return {"client": client, "codes": codes, "backends": backends}


def ingress_class_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Record working routes and directly reachable Service backends."""

    def check():
        sample = ingress_class_sample(failure)
        ok = (
            bool(sample["codes"])
            and all(
                answered(code) and code != "404" for code in sample["codes"].values()
            )
            and all(
                backend["endpoints"] and backend["reachable"] is True
                for backend in sample["backends"].values()
            )
        )
        return ok, sample

    ok, sample = wait_for(check)
    failure._audit_ingress_class = sample
    return ok, sample


def ingress_class_broken(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The selected Ingress returns 404; its Services still answer directly."""
    before = getattr(failure, "_audit_ingress_class", None) or {}
    original = getattr(failure, "_original", None) or failure.live_ingress(params)
    targets = {
        f"http://{rule.get('host', '')}{path.get('path', '/')}"
        for rule in original["spec"].get("rules", [])
        for path in (rule.get("http") or {}).get("paths", [])
        if (path.get("backend") or {}).get("service")
    }

    def check():
        sample = ingress_class_sample(failure)
        codes = sample["codes"]
        ok = (
            bool(targets)
            and targets <= codes.keys()
            and all(codes[url] == "404" for url in targets)
            and all(
                code == before.get("codes", {}).get(url)
                for url, code in codes.items()
                if url not in targets
            )
            and bool(sample["backends"])
            and sample["backends"] == before.get("backends")
        )
        return ok, {
            **sample,
            "ingress": failure.ingress_ref,
            "targets": sorted(targets),
        }

    ok, details = wait_for(check)
    return ok, build_verify_result(failure, ok, details)
