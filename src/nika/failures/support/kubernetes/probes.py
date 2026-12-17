"""Shared Kubernetes HTTP, DNS, and pod observation primitives (cross-domain)."""

from __future__ import annotations

import shlex
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from nika.failures.support import audit_state
from nika.failures.support.kubernetes.node_filter import NodeFilterError
from nika.failures.support.kubernetes.objects import traffic_backends
from nika.probes.results import build_verify_result
from nika.service.lab.k8s_api import K8sCommandError

# Cluster DNS is the one ClusterIP Service every k3s lab runs, so a name lookup
# through its virtual IP is the Service-routing request a workload makes first.
DNS_SERVICE = ("kube-dns", "kube-system")
DNS_LOOKUPS = 3

_HTTP_TIMEOUT_SEC = 5
_HTTP_STATUS_MARKER = "__http_status="
_ENTRY_WAIT_SEC = 90.0


def running_pods(k8s: Any, control: str) -> list[dict[str, Any]]:
    pods = []
    for item in k8s.kubectl_json(control, "get pods -A").get("items", []):
        status = item.get("status") or {}
        if status.get("phase") != "Running":
            continue
        pods.append(
            {
                "name": item["metadata"]["name"],
                "namespace": item["metadata"]["namespace"],
                "node": (item.get("spec") or {}).get("nodeName", ""),
                "ready": any(
                    cond.get("type") == "Ready" and cond.get("status") == "True"
                    for cond in status.get("conditions") or []
                ),
            }
        )
    return sorted(pods, key=lambda pod: (pod["namespace"], pod["name"]))


def cluster_dns(failure: Any, params: Any) -> dict[str, Any]:
    k8s = failure.runtime.lab_api
    control = failure.control_node(params)
    name, namespace = DNS_SERVICE
    return {
        "cluster_ip": k8s.k8s_service_cluster_ip(control, name, namespace=namespace),
        "pod_ips": k8s.k8s_service_endpoint_addresses(
            control, name, namespace=namespace
        ),
    }


def dns_lookups(failure: Any, node: str, server: str) -> int:
    """Successful lookups of a cluster name from ``node``'s own network stack."""
    k8s = failure.runtime.lab_api
    return sum(k8s.k8s_host_dns_ok(node, server) for _ in range(DNS_LOOKUPS))


def k8s_client(failure: Any) -> str:
    from nika.net_env.net_env_pool import get_probe_path

    path = get_probe_path(failure.scenario_name)
    return getattr(path, "src_host", None) or "client"


@dataclass(frozen=True)
class HttpProbeRequest:
    """One user-facing HTTP request used by Service-entry symptom probes."""

    method: str = "GET"
    url: str = ""
    body: str | None = None
    content_type: str | None = None
    success_contains: str = ""

    def succeeded(self, status: str, body: str = "") -> bool:
        if not status.isdigit():
            return False
        code = int(status)
        if self.success_contains:
            return 200 <= code < 300 and self.success_contains in body
        return 100 <= code < 500


def backend_request(failure: Any, url: str) -> HttpProbeRequest:
    net_env = getattr(failure, "net_env", None)
    builder = getattr(net_env, "http_backend_request", None) if net_env else None
    if not callable(builder):
        return HttpProbeRequest(url=url)
    spec = builder(url)
    if not isinstance(spec, Mapping):
        raise TypeError("http_backend_request must return a mapping")
    return HttpProbeRequest(
        method=spec.get("method") or "GET",
        url=spec.get("url") or url,
        body=spec.get("body"),
        content_type=spec.get("content_type"),
        success_contains=spec.get("success_contains") or "",
    )


def http_exchange(
    failure: Any, host: str, request: HttpProbeRequest
) -> tuple[str, str]:
    extra = ""
    if request.method != "GET":
        extra += f" -X {shlex.quote(request.method)}"
    if request.body is not None:
        content_type = request.content_type or "application/json"
        extra += f" -H {shlex.quote(f'Content-Type: {content_type}')}"
        extra += f" --data-binary {shlex.quote(request.body)}"
    output_option = "" if request.success_contains else " -o /dev/null"
    try:
        output = failure.runtime.exec(
            host,
            f"curl -s{output_option} "
            f"-m {_HTTP_TIMEOUT_SEC} -w '\\n{_HTTP_STATUS_MARKER}%{{http_code}}'{extra} "
            f"{shlex.quote(request.url)}",
            timeout=_HTTP_TIMEOUT_SEC + 10,
        )
    except Exception as exc:
        raise K8sCommandError(f"HTTP probe on {host!r} failed: {exc}") from exc
    body, separator, status = output.rpartition(_HTTP_STATUS_MARKER)
    status = status.strip()
    if (
        output.startswith("[TIMEOUT]")
        or not separator
        or len(status) != 3
        or not status.isdigit()
    ):
        raise K8sCommandError(
            f"Invalid HTTP probe output on {host!r}: {output[:200]!r}"
        )
    return status, body.rstrip("\n")


def http_code(failure: Any, host: str, url: str) -> str:
    """HTTP status ``url`` returns to ``host``; ``000`` when the request fails."""
    return http_exchange(failure, host, backend_request(failure, url))[0]


def wait_for(check, timeout: float = _ENTRY_WAIT_SEC):
    deadline = time.monotonic() + timeout
    while True:
        try:
            ok, details = check()
        except (K8sCommandError, NodeFilterError) as exc:
            ok, details = False, {"error": str(exc)}
        if ok or time.monotonic() >= deadline:
            return ok, details
        time.sleep(5.0)


def verify_when_ready(
    failure: Any, check: Callable[[], tuple[bool, dict[str, Any]]]
) -> tuple[bool, dict[str, Any]]:
    ok, details = wait_for(check)
    return ok, build_verify_result(failure, ok, details)


def service_urls(failure: Any) -> dict[str, str]:
    """``namespace/service`` -> the URL that depends on that Service."""
    k8s = failure.runtime.lab_api
    control = failure.control_node()
    return {
        f"{namespace}/{service}": url
        for namespace, service, url in traffic_backends(k8s, control)
    }


def service_probes(failure: Any) -> dict[str, HttpProbeRequest]:
    """``namespace/service`` -> the user-facing request that depends on that Service."""
    return {
        ref: backend_request(failure, url) for ref, url in service_urls(failure).items()
    }


def answered(code: str) -> bool:
    """The backend answered: any status below 500 (a bare path may return 4xx)."""
    return code.isdigit() and 100 <= int(code) < 500


def target_port_baseline(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """Every Ingress or business-traffic URL gets an answer from its backend."""
    client = k8s_client(failure)
    probes = service_probes(failure)
    results = {
        ref: http_exchange(failure, client, probe) for ref, probe in probes.items()
    }
    codes = {ref: status for ref, (status, _body) in results.items()}
    state = audit_state(failure)
    state["service_codes"] = codes
    state["service_probes"] = probes
    ok = bool(results) and all(
        probes[ref].succeeded(status, body) for ref, (status, body) in results.items()
    )
    return ok, {"client": client, "codes": codes}


def service_failure(
    failure: Any,
    observe: Callable[[], tuple[bool, dict[str, Any]]] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Check traffic and optional cluster evidence in the same polling attempt."""
    client = k8s_client(failure)
    state = audit_state(failure)
    probes = state.get("service_probes") or service_probes(failure)
    before = state.get("service_codes") or {}
    target = failure.service_ref

    def check():
        results = {
            ref: http_exchange(failure, client, probe) for ref, probe in probes.items()
        }
        codes = {ref: status for ref, (status, _body) in results.items()}
        observed, sample = observe() if observe is not None else (True, {})
        ok = (
            target in results
            and not probes[target].succeeded(*results[target])
            and all(
                code == before.get(ref) for ref, code in codes.items() if ref != target
            )
            and observed
        )
        return ok, {
            "client": client,
            "service": target,
            "before": before,
            "codes": codes,
            **sample,
        }

    return verify_when_ready(failure, check)


def target_port_broken(failure: Any, params: Any) -> tuple[bool, dict[str, Any]]:
    """The changed Service's URL gets no answer; the other URLs answer as before."""
    return service_failure(failure)
