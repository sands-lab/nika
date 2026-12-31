"""Kubernetes VXLAN overlay neighbor symptom probes (test-path only)."""

from __future__ import annotations

from typing import Any

from nika.probes.results import build_verify_result
from nika.service.lab.k8s_api import K8sCommandError


def _pod_ip_on_device(failure: Any, params: Any, device: str) -> str | None:
    """A Running, non-hostNetwork pod IP scheduled on ``device``."""
    k8s = failure.runtime.lab_api
    control = failure.control_node(params)
    k8s_node = k8s.k8s_node_for_device(control, device, devices=failure.cluster_nodes())
    preferred: list[str] = []
    other: list[str] = []
    for item in k8s.kubectl_json(control, "get pods -A").get("items", []):
        spec = item.get("spec") or {}
        status = item.get("status") or {}
        if spec.get("hostNetwork") or status.get("phase") != "Running":
            continue
        if spec.get("nodeName") != k8s_node:
            continue
        ip = status.get("podIP") or ""
        if not ip:
            continue
        ns = (item.get("metadata") or {}).get("namespace") or ""
        if ns == "monitoring":
            preferred.append(ip)
        elif ns not in {"kube-system", "metallb-system"}:
            other.append(ip)
    return (preferred or other or [None])[0]


def _overlay_sample(failure: Any, params: Any) -> dict[str, Any]:
    node = params.node_name
    peer = params.peer_name
    others = sorted(
        name for name in failure.cluster_nodes() if name not in {node, peer}
    )
    if not node or not peer or not others:
        return {"error": "no_overlay_probe_pair", "node": node, "peer": peer}
    control_src = others[0]
    control_dst_node = others[1] if len(others) > 1 else control_src
    try:
        peer_pod = _pod_ip_on_device(failure, params, peer)
        other_pod = _pod_ip_on_device(failure, params, control_dst_node)
    except K8sCommandError as exc:
        return {"error": str(exc), "node": node, "peer": peer}
    if not peer_pod or not other_pod:
        return {
            "error": "no_pod_ip",
            "node": node,
            "peer": peer,
            "peer_pod": peer_pod,
            "other_pod": other_pod,
        }
    runtime = failure.runtime
    return {
        "node": node,
        "peer": peer,
        "control_src": control_src,
        "peer_pod": peer_pod,
        "other_pod": other_pod,
        "node_to_peer": runtime.ping_ok(node, peer_pod, count=2),
        "node_to_other": runtime.ping_ok(node, other_pod, count=2),
        "control_to_peer": runtime.ping_ok(control_src, peer_pod, count=2),
    }


def vxlan_neighbor_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    try:
        sample = _overlay_sample(failure, params)
    except K8sCommandError as exc:
        return False, {"error": str(exc)}
    healthy = "error" not in sample and all(
        sample[key] is True
        for key in ("node_to_peer", "node_to_other", "control_to_peer")
    )
    return healthy, sample


def vxlan_neighbor_stale(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """One overlay pair is lost; the affected node and a control pair still reach others."""
    try:
        sample = _overlay_sample(failure, params)
    except K8sCommandError as exc:
        return False, {"error": str(exc)}
    if "error" in sample:
        return False, sample
    control_ok = sample["node_to_other"] is True and sample["control_to_peer"] is True
    verified = sample["node_to_peer"] is False and control_ok
    return verified, build_verify_result(
        failure, verified, {**sample, "control_ok": control_ok}
    )
