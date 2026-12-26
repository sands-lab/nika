"""Shared Kubernetes object-edit and traffic-backend helpers."""

from __future__ import annotations

import json
import shlex
from collections.abc import Callable
from typing import Any

from nika.failures.rca import UnresolvedRootCauseError, node_resource
from nika.failures.support.kubernetes.base import SYSTEM_NAMESPACES
from nika.service.lab.k8s_api import K8sCommandError

DEFAULT_PROBE_NAMESPACE = "default"

LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"


def _object_ref(obj: dict[str, Any]) -> str:
    meta = obj["metadata"]
    scope = f" -n {meta['namespace']}" if meta.get("namespace") else ""
    return f"{obj['kind'].lower()} {meta['name']}{scope}"


def edit_spec(
    k8s: Any,
    control: str,
    obj: dict[str, Any],
    edit: Callable[[dict], None],
    *,
    annotations: dict[str, str | None] | None = None,
) -> None:
    """Edit the spec and selected annotations in the live and last-applied objects.

    The annotation then shows the edited manifest an operator would have
    applied, not the server-filled live object.
    """
    spec = json.loads(json.dumps(obj["spec"]))
    edit(spec)
    _patch_spec(k8s, control, obj, obj["spec"], spec)
    if annotations:
        _patch_annotations(k8s, control, obj, annotations)
    applied = (obj["metadata"].get("annotations") or {}).get(LAST_APPLIED)
    if applied:
        manifest = json.loads(applied)
        edit(manifest.setdefault("spec", {}))
        if annotations:
            target = manifest.setdefault("metadata", {}).setdefault("annotations", {})
            for key, value in annotations.items():
                if value is None:
                    target.pop(key, None)
                else:
                    target[key] = value
        _annotate(k8s, control, obj, json.dumps(manifest, separators=(",", ":")))


def restore_spec(
    k8s: Any,
    control: str,
    obj: dict[str, Any],
    *,
    annotation_keys: tuple[str, ...] = (),
) -> None:
    """Restore the spec, selected annotations, and last-applied manifest."""
    live = k8s.kubectl_json(control, f"get {_object_ref(obj)}")
    _patch_spec(k8s, control, obj, live["spec"], obj["spec"])
    if annotation_keys:
        original = obj["metadata"].get("annotations") or {}
        _patch_annotations(
            k8s, control, obj, {key: original.get(key) for key in annotation_keys}
        )
    _annotate(
        k8s, control, obj, (obj["metadata"].get("annotations") or {}).get(LAST_APPLIED)
    )


def _patch_spec(k8s, control, obj, current: dict, wanted: dict) -> None:
    # A merge patch keeps keys it does not name; null the ones to drop.
    patch = {"spec": {**dict.fromkeys(set(current) - set(wanted)), **wanted}}
    k8s.kubectl(
        control,
        f"patch {_object_ref(obj)} --type=merge -p {shlex.quote(json.dumps(patch))}",
    )


def _patch_annotations(k8s, control, obj, annotations: dict[str, str | None]) -> None:
    patch = {"metadata": {"annotations": annotations}}
    k8s.kubectl(
        control,
        f"patch {_object_ref(obj)} --type=merge -p {shlex.quote(json.dumps(patch))}",
    )


def _annotate(k8s, control, obj, value: str | None) -> None:
    setting = f"{LAST_APPLIED}={value}" if value is not None else f"{LAST_APPLIED}-"
    k8s.kubectl(
        control, f"annotate {_object_ref(obj)} --overwrite {shlex.quote(setting)}"
    )


def ingress_backends(k8s: Any, control: str) -> list[tuple[str, str, str, str]]:
    """``(namespace, service, host, path)`` for each Ingress HTTP backend, sorted."""
    backends = []
    for item in k8s.kubectl_json(control, "get ingress -A").get("items", []):
        namespace = item["metadata"]["namespace"]
        for rule in item["spec"].get("rules", []):
            for path in (rule.get("http") or {}).get("paths", []):
                service = ((path.get("backend") or {}).get("service") or {}).get("name")
                if service:
                    backends.append(
                        (
                            namespace,
                            service,
                            rule.get("host", ""),
                            path.get("path", "/"),
                        )
                    )
    return sorted(backends)


def _resource_items(k8s: Any, control: str, resource: str) -> list[dict[str, Any]]:
    result = k8s.kubectl(control, f"get {resource} -A -o json", check=False)
    if not result.ok:
        if "doesn't have a resource type" in result.stderr:
            return []
        raise K8sCommandError(
            f"Cannot read {resource}: {result.stderr or result.stdout}"
        )
    payload = result.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise K8sCommandError(f"Invalid {resource} list: {payload!r}")
    return payload["items"]


def traffic_backends(k8s: Any, control: str) -> list[tuple[str, str, str]]:
    """``(namespace, service, url)`` for Services on user-visible HTTP paths.

    Prefers Ingress HTTP backends. When the cluster has none, uses each
    InferencePool endpoint-picker Service and the first Gateway address.
    """
    backends = [
        (namespace, service, f"http://{host}{path}")
        for namespace, service, host, path in ingress_backends(k8s, control)
    ]
    if backends:
        return backends
    ip = ""
    for gateway in _resource_items(k8s, control, "gateway"):
        for address in (gateway.get("status") or {}).get("addresses") or []:
            value = address.get("value") or ""
            if value:
                ip = value
                break
        if ip:
            break
    if not ip:
        return []
    url = f"http://{ip}/"
    pickers = []
    for pool in _resource_items(k8s, control, "inferencepool"):
        ref = (pool.get("spec") or {}).get("endpointPickerRef") or {}
        name = ref.get("name")
        if name and (ref.get("kind") or "Service") == "Service":
            pickers.append((pool["metadata"]["namespace"], name, url))
    return sorted(pickers)


def selected_service(
    k8s: Any, control: str, service_name: str, namespace: str
) -> tuple[str, str]:
    """Return ``(namespace, name)`` for an explicit Service or the first traffic backend."""
    if service_name:
        return namespace or DEFAULT_PROBE_NAMESPACE, service_name
    backends = [
        backend
        for backend in traffic_backends(k8s, control)
        if not namespace or backend[0] == namespace
    ]
    if not backends:
        raise ValueError("No Ingress or business-traffic Service to change.")
    return backends[0][0], backends[0][1]


def control_node_root_cause(failure: Any, params: Any) -> list[Any]:
    """Return ``[node_resource(control)]`` for cluster-scoped K8s object faults."""
    control = getattr(params, "control_node", None) or failure.control_node(params)
    if not control:
        raise UnresolvedRootCauseError("No Kubernetes control-plane node.")
    return [node_resource(control)]


def pod_template_labels(deploy: dict[str, Any]) -> dict[str, str]:
    """Return the label dict on a Deployment's Pod template."""
    return dict(
        (((deploy.get("spec") or {}).get("template") or {}).get("metadata") or {}).get(
            "labels"
        )
        or {}
    )


def selector_matches(selector: dict[str, str], labels: dict[str, str]) -> bool:
    """Whether non-empty ``selector`` is a subset of ``labels``."""
    return bool(selector) and all(
        labels.get(key) == value for key, value in selector.items()
    )


def deployment_object(
    k8s: Any, control: str, name: str, namespace: str
) -> dict[str, Any]:
    """Load Deployment ``name``, using ``namespace`` when set, otherwise the unique match."""
    if namespace:
        item = k8s.kubectl_json(control, f"get deploy {name} -n {namespace}")
        item["kind"] = item.get("kind") or "Deployment"
        return item
    matched = [
        item
        for item in k8s.kubectl_json(control, "get deploy -A").get("items", [])
        if item["metadata"]["name"] == name
    ]
    if not matched:
        raise ValueError(f"Deployment {name!r} not found.")
    if len(matched) > 1:
        namespaces = sorted(item["metadata"]["namespace"] for item in matched)
        raise ValueError(f"Deployment {name!r} exists in {namespaces}; pass namespace.")
    item = matched[0]
    item["kind"] = item.get("kind") or "Deployment"
    return item


def deployment_for_service(
    k8s: Any, control: str, namespace: str, service_name: str
) -> dict[str, Any]:
    """Return the Deployment whose Pod template matches ``service_name``."""
    service = k8s.kubectl_json(control, f"get service {service_name} -n {namespace}")
    selector = dict((service.get("spec") or {}).get("selector") or {})
    if not selector:
        raise ValueError(f"Service {namespace}/{service_name} has no selector.")
    matched = []
    for item in k8s.kubectl_json(control, f"get deploy -n {namespace}").get(
        "items", []
    ):
        if selector_matches(selector, pod_template_labels(item)):
            item["kind"] = item.get("kind") or "Deployment"
            matched.append(item)
    if not matched:
        raise ValueError(
            f"No Deployment in {namespace} matches Service {service_name}'s selector."
        )
    if len(matched) != 1:
        raise ValueError(
            f"Several Deployments in {namespace} match Service {service_name}."
        )
    return matched[0]


def services_for_deployment(
    k8s: Any, control: str, deploy: dict[str, Any]
) -> list[tuple[str, str]]:
    """Services in the Deployment's namespace whose selectors match its Pods."""
    namespace = deploy["metadata"]["namespace"]
    labels = pod_template_labels(deploy)
    if not labels:
        raise ValueError(
            f"Deployment {namespace}/{deploy['metadata']['name']} has no Pod labels."
        )
    matched = []
    for item in k8s.kubectl_json(control, f"get svc -n {namespace}").get("items", []):
        selector = dict((item.get("spec") or {}).get("selector") or {})
        if selector_matches(selector, labels):
            matched.append((namespace, item["metadata"]["name"]))
    return sorted(matched)


def deployment_restored(live: dict[str, Any], original: dict[str, Any]) -> bool:
    """Whether ``live`` Deployment spec and ready/available counts match ``original``."""
    wanted = original["spec"].get("replicas", 1)
    status = live.get("status") or {}
    return (
        live["spec"] == original["spec"]
        and status.get("observedGeneration", 0) >= live["metadata"]["generation"]
        and all(
            status.get(key, 0) == wanted
            for key in (
                "replicas",
                "updatedReplicas",
                "readyReplicas",
                "availableReplicas",
            )
        )
    )


def local_volume_nodes(k8s: Any, control: str) -> list[str]:
    """Hostnames of local PersistentVolumes bound to a non-system claim."""
    nodes: list[str] = []
    for item in k8s.kubectl_json(control, "get pv").get("items", []):
        claim = (item.get("spec") or {}).get("claimRef") or {}
        if not claim.get("name") or claim.get("namespace") in SYSTEM_NAMESPACES:
            continue
        terms = (
            ((item.get("spec") or {}).get("nodeAffinity") or {}).get("required") or {}
        ).get("nodeSelectorTerms") or []
        for term in terms:
            for expr in term.get("matchExpressions") or []:
                if (
                    expr.get("key") == "kubernetes.io/hostname"
                    and expr.get("operator") == "In"
                ):
                    nodes.extend(str(value) for value in expr.get("values") or [])
    return sorted(set(nodes))


def restore_specs_and_poll(
    failure: Any,
    params: Any,
    originals: list[dict[str, Any]] | dict[str, Any] | None,
    *,
    missing_error: str,
    check_restored: Callable[[], tuple[bool, dict[str, Any]]],
    timeout: float | None = None,
) -> dict:
    """Restore one or more saved K8s object specs and poll until ``check_restored`` passes."""
    if not originals:
        return {"verified": False, "details": {"error": missing_error}}
    items = [originals] if isinstance(originals, dict) else list(originals)
    control = failure.control_node(params)
    for item in items:
        restore_spec(failure.runtime.lab_api, control, item)
    return failure.poll_verify(check_restored, timeout=timeout)
