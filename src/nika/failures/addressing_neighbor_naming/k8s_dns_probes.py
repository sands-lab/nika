"""Kubernetes CoreDNS isolation symptom probes (test-path only)."""

from __future__ import annotations

from typing import Any

from nika.failures.support.kubernetes.node_filter import NodeFilter
from nika.failures.support.kubernetes.probes import (
    DNS_LOOKUPS,
    cluster_dns,
    dns_lookups,
)
from nika.probes.results import build_verify_result
from nika.service.lab.k8s_api import K8sCommandError

_DNS_METRICS_PORT = 9153


def _coredns_sample(failure: Any, params: Any) -> dict[str, Any]:
    k8s = failure.runtime.lab_api
    hosting = set(failure._dns_pod_nodes(params, k8s))
    candidates = [params.symptom_host] if params.symptom_host else []
    candidates += sorted(failure.cluster_nodes())
    observer = next((n for n in candidates if n and n not in hosting), None)
    dns = cluster_dns(failure, params)
    if observer is None or not dns["cluster_ip"] or not dns["pod_ips"]:
        return {"error": "no_dns_observer", **dns, "coredns_nodes": sorted(hosting)}
    return {
        "observer": observer,
        "coredns_nodes": sorted(hosting),
        **dns,
        "lookups_ok": dns_lookups(failure, observer, dns["cluster_ip"]),
        "lookups": DNS_LOOKUPS,
        # The same CoreDNS pod answers TCP on its metrics port by IP.
        "pod_reachable": NodeFilter(failure.runtime, observer).tcp_reachable(
            dns["pod_ips"][0], _DNS_METRICS_PORT
        ),
    }


def coredns_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    try:
        sample = _coredns_sample(failure, params)
    except K8sCommandError as exc:
        return False, {"error": str(exc)}
    healthy = (
        "error" not in sample
        and sample["lookups_ok"] == DNS_LOOKUPS
        and sample["pod_reachable"] is True
    )
    return healthy, sample


def coredns_isolated(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Another node's lookups fail while the CoreDNS pod stays reachable by IP."""
    try:
        sample = _coredns_sample(failure, params)
    except K8sCommandError as exc:
        return False, {"error": str(exc)}
    if "error" in sample:
        return False, sample
    control_ok = sample["pod_reachable"] is True
    verified = sample["lookups_ok"] == 0 and control_ok
    return verified, build_verify_result(
        failure, verified, {**sample, "control_ok": control_ok}
    )
