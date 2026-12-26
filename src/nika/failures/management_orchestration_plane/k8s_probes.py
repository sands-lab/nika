"""Kubernetes worker-partition, scaling, taint, and readiness symptom probes (test-path only)."""

from __future__ import annotations

from typing import Any

from nika.failures.support import audit_state
from nika.failures.support.kubernetes.base import (
    LOGS_REQUEST_TIMEOUT_SEC,
    SYSTEM_NAMESPACES,
)
from nika.failures.support.kubernetes.probes import (
    answered,
    http_code,
    k8s_client,
    running_pods,
    service_failure,
    service_urls,
    target_port_baseline,
    target_port_broken,
    verify_when_ready,
    wait_for,
)
from nika.probes.results import build_verify_result
from nika.service.lab.k8s_api import K8sCommandError


def _logs(k8s: Any, control: str, pod: dict[str, Any] | None) -> dict[str, Any]:
    if pod is None:
        return {"pod": None, "ok": None}
    result = k8s.kubectl(
        control,
        f"logs {pod['name']} -n {pod['namespace']} --all-containers --tail=1",
        timeout=LOGS_REQUEST_TIMEOUT_SEC,
        check=False,
    )
    return {
        "pod": f"{pod['namespace']}/{pod['name']}",
        "ok": result.ok,
        "stderr": result.stderr[:200],
    }


def _sample(failure: Any, params: Any) -> dict[str, Any]:
    k8s = failure.runtime.lab_api
    control = failure.control_node(params)
    node_name = k8s.k8s_node_for_device(
        control, failure._target_device(params), devices=failure.cluster_nodes()
    )
    nodes = {entry["name"]: entry for entry in k8s.k8s_nodes(control)}
    target = nodes.get(node_name) or {}
    pods = running_pods(k8s, control)
    on_node = [pod for pod in pods if pod["node"] == node_name]
    healthy_pod = next(
        (
            pod
            for pod in pods
            if pod["node"] != node_name
            and pod["ready"]
            and nodes.get(pod["node"], {}).get("ready")
        ),
        None,
    )
    slices = k8s.kubectl_json(control, "get endpointslices -A").get("items", [])
    endpoint_ready = [
        (endpoint.get("conditions") or {}).get("ready") is not False
        for item in slices
        for endpoint in item.get("endpoints") or []
        if endpoint.get("nodeName") == node_name
    ]
    node_ip = target.get("internal_ip")
    return {
        "k8s_node": node_name,
        "node_ready": target.get("ready"),
        "node_ip": node_ip,
        "node_pingable": bool(node_ip)
        and failure.runtime.ping_ok(control, node_ip, count=2),
        "pods_on_node": len(on_node),
        "pods_ready_on_node": sum(pod["ready"] for pod in on_node),
        "node_endpoints": len(endpoint_ready),
        "node_endpoints_ready": sum(endpoint_ready),
        "logs": _logs(k8s, control, on_node[0] if on_node else None),
        "control_logs": _logs(k8s, control, healthy_pod),
    }


def worker_partition_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    try:
        sample = _sample(failure, params)
    except K8sCommandError as exc:
        return False, {"error": str(exc)}
    healthy = bool(
        sample["node_ready"] is True
        and sample["node_pingable"]
        and sample["pods_ready_on_node"] > 0
        and (sample["node_endpoints"] == 0 or sample["node_endpoints_ready"] > 0)
        and sample["logs"]["ok"] is True
        and sample["control_logs"]["ok"] is True
    )
    return healthy, sample


def worker_partition(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """NotReady worker whose pods leave endpoints and refuse logs, still pingable."""
    try:
        sample = _sample(failure, params)
    except K8sCommandError as exc:
        return False, {"error": str(exc)}
    control_ok = sample["control_logs"]["ok"] is True
    verified = bool(
        sample["node_ready"] is False
        and sample["node_pingable"]
        and sample["pods_on_node"] > 0
        and sample["pods_ready_on_node"] == 0
        and sample["node_endpoints_ready"] == 0
        and control_ok
        and sample["logs"]["ok"] is False
    )
    return verified, build_verify_result(
        failure, verified, {**sample, "control_ok": control_ok}
    )


def _deployment_sample(failure: Any) -> dict[str, Any]:
    k8s = failure.runtime.lab_api
    control = failure.control_node()
    namespace, name = (failure.deployment_ref or "/").split("/", 1)
    if not name:
        return {"replicas": None, "pods": 0, "ready_pods": 0}
    deploy = k8s.kubectl_json(control, f"get deploy {name} -n {namespace}")
    selector = ((deploy.get("spec") or {}).get("selector") or {}).get(
        "matchLabels"
    ) or {}
    selector_s = ",".join(f"{key}={value}" for key, value in sorted(selector.items()))
    pods = (
        k8s.k8s_pods(control, namespace=namespace, selector=selector_s)
        if selector_s
        else []
    )
    replicas = (deploy.get("spec") or {}).get("replicas")
    return {
        "replicas": int(replicas) if replicas is not None else 0,
        "pods": len(pods),
        "ready_pods": sum(
            1 for pod in pods if pod.get("ready") and pod.get("phase") == "Running"
        ),
    }


def replicas_zero_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Traffic URLs answer and the target Deployment still has replicas."""
    if not failure.deployment_ref:
        namespace, name, service_ns, service = failure._targets(params)
        failure.deployment_ref = f"{namespace}/{name}"
        failure.service_ref = f"{service_ns}/{service}" if service else None
    ok, sample = target_port_baseline(failure, params)
    deploy = _deployment_sample(failure)
    return ok and bool(deploy["replicas"]), {**sample, **deploy}


def replicas_zero_broken(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The Deployment has no replicas or Pods; its URL fails; others still answer."""

    def observe():
        sample = _deployment_sample(failure)
        drained = sample["replicas"] == sample["pods"] == sample["ready_pods"] == 0
        return drained, {"deployment": failure.deployment_ref, **sample}

    return service_failure(failure, observe)


def _pending_business_pods(failure: Any) -> list[dict[str, Any]]:
    k8s = failure.runtime.lab_api
    control = failure.control_node()
    pending = []
    for item in k8s.kubectl_json(control, "get pods -A").get("items", []):
        namespace = (item.get("metadata") or {}).get("namespace") or ""
        if namespace in SYSTEM_NAMESPACES:
            continue
        if (item.get("status") or {}).get("phase") != "Pending":
            continue
        conditions = (item.get("status") or {}).get("conditions") or [{}]
        pending.append(
            {
                "name": (item.get("metadata") or {}).get("name"),
                "namespace": namespace,
                "reason": conditions[-1].get("reason"),
            }
        )
    return pending


def noexecute_taint_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Traffic URLs answer and the node does not carry the injected taint."""
    ok, sample = target_port_baseline(failure, params)
    present = failure._taint_present(params)
    pending = _pending_business_pods(failure)
    return ok and not present and not pending, {
        **sample,
        "taint_present": present,
        "pending": pending,
    }


def noexecute_taint_broken(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The taint is present; one application path fails; a sibling path still answers."""
    client = k8s_client(failure)
    urls = service_urls(failure)
    before = audit_state(failure).get("service_codes") or {}

    def check():
        codes = {ref: http_code(failure, client, url) for ref, url in urls.items()}
        pending = _pending_business_pods(failure)
        failed = [
            ref
            for ref, code in codes.items()
            if before.get(ref) and answered(before[ref]) and not answered(code)
        ]
        still_ok = [
            ref
            for ref, code in codes.items()
            if before.get(ref) and answered(before[ref]) and answered(code)
        ]
        taint_present = failure._taint_present(params)
        ok = taint_present and bool(failed) and bool(still_ok) and bool(pending)
        return ok, {
            "client": client,
            "node": failure.k8s_node,
            "taint": failure.taint,
            "taint_present": taint_present,
            "before": before,
            "codes": codes,
            "failed": failed,
            "still_ok": still_ok,
            "pending": pending,
        }

    return verify_when_ready(failure, check)


def readiness_sample(failure: Any, params: Any) -> dict[str, Any]:
    """Count running/ready Pods, EndpointSlice readiness, and kubelet failures."""
    k8s = failure.runtime.lab_api
    control = failure.control_node(params)
    namespace, name = failure.deployment_ref.split("/", 1)
    deploy = k8s.kubectl_json(control, f"get deploy {name} -n {namespace}")
    selector = deploy["spec"]["selector"]["matchLabels"]
    labels = ",".join(f"{key}={value}" for key, value in sorted(selector.items()))
    pods = k8s.k8s_pods(control, namespace=namespace, selector=labels)
    service_ns, service = failure.service_ref.split("/", 1)
    slices = k8s.kubectl_json(
        control,
        f"get endpointslices -n {service_ns} -l kubernetes.io/service-name={service}",
    )
    endpoints = [
        ep for item in slices.get("items") or [] for ep in item.get("endpoints") or []
    ]
    events = k8s.kubectl_json(control, f"get events -n {namespace}")
    names = {pod["name"] for pod in pods}
    failures = [
        event.get("message", "")
        for event in events.get("items", [])
        if (event.get("involvedObject") or {}).get("name") in names
        and "Readiness probe failed" in event.get("message", "")
    ]
    return {
        "replicas": int(deploy["spec"].get("replicas") or 0),
        "pods": len(pods),
        "ready_pods": sum(
            pod.get("ready") and pod.get("phase") == "Running" for pod in pods
        ),
        "running_pods": sum(pod.get("phase") == "Running" for pod in pods),
        "ready_endpoints": sum(
            (ep.get("conditions") or {}).get("ready") is True for ep in endpoints
        ),
        "not_ready_endpoints": sum(
            (ep.get("conditions") or {}).get("ready") is False for ep in endpoints
        ),
        "readiness_failures": failures,
        "nodes_ready": all(node.get("ready") for node in k8s.k8s_nodes(control)),
    }


def _readiness_invariants(failure: Any, params: Any) -> dict[str, Any]:
    k8s = failure.runtime.lab_api
    control = failure.control_node(params)
    return {
        resource: {
            f"{item['metadata']['namespace']}/{item['metadata']['name']}": item["spec"]
            for item in k8s.kubectl_json(control, f"get {resource} -A").get("items", [])
        }
        for resource in ("services", "ingresses")
    }


def readiness_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    namespace, name, service_ns, service = failure._targets(params)
    failure.deployment_ref = f"{namespace}/{name}"
    failure.service_ref = f"{service_ns}/{service}"
    failure._audit_readiness_invariants = _readiness_invariants(failure, params)
    ok, traffic = target_port_baseline(failure, params)
    sample = readiness_sample(failure, params)
    healthy = (
        sample["replicas"] > 0
        and sample["ready_pods"] == sample["replicas"]
        and sample["ready_endpoints"] > 0
        and sample["nodes_ready"]
    )
    return ok and healthy, {**traffic, **sample}


def readiness_broken(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    def check():
        sample = readiness_sample(failure, params)
        ok = (
            sample["pods"] >= sample["replicas"] > 0
            and sample["running_pods"] == sample["pods"]
            and sample["ready_pods"] == 0
            and sample["ready_endpoints"] == 0
            and sample["not_ready_endpoints"] >= sample["replicas"]
            and bool(sample["readiness_failures"])
            and sample["nodes_ready"]
        )
        return ok, sample

    ok, details = wait_for(check, timeout=900)
    traffic_ok, traffic = target_port_broken(failure, params)
    unchanged = (
        _readiness_invariants(failure, params) == failure._audit_readiness_invariants
    )
    details["services_and_ingresses_unchanged"] = unchanged
    ok = ok and traffic_ok and unchanged
    return ok, build_verify_result(failure, ok, {**details, "traffic": traffic})
