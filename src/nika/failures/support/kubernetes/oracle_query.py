"""Compact-JSON kubectl query builders and evidence helpers for K8s oracle playbooks."""

from __future__ import annotations

import json
import shlex

_COMPACT_DICT_FILTER = """
def compact(value):
    if isinstance(value, list):
        return [compact(item) for item in value]
    if isinstance(value, dict):
        return {k: v if k in {'labels', 'selector', 'matchLabels'} else compact(v) for k, v in value.items() if k in keys}
    return value
"""


def oracle_workload_query(resources: str, fields: str) -> str:
    """Read workload evidence without annotations or unrelated specification fields."""
    script = (
        "\nimport json, sys\n"
        f"keys = set('kind items metadata name namespace labels deletionTimestamp spec status {fields}'.split())"
        + _COMPACT_DICT_FILTER
        + """data = json.load(sys.stdin)
data['items'] = [o for o in data['items'] if o.get('kind') != 'Event' or 'readiness probe failed' in o.get('message', '').lower()]
if 'taints' in keys:
    data['items'] = [o for o in data['items'] if o['kind'] != 'Pod' or o.get('status', {}).get('phase') == 'Pending']
if 'readinessProbe' in keys:
    namespaces = set()
    for pod in data['items']:
        if pod['kind'] != 'Pod':
            continue
        statuses = pod.get('status', {}).get('containerStatuses', [])
        if not statuses or not all(s.get('state', {}).get('running') and not s.get('ready') for s in statuses):
            continue
        for container in pod['spec']['containers']:
            probe = container.get('readinessProbe', {})
            port = next((probe[h].get('port') for h in ('httpGet', 'tcpSocket', 'grpc') if h in probe), None)
            if isinstance(port, int) and port not in {p['containerPort'] for p in container.get('ports', [])}:
                namespaces.add(pod['metadata']['namespace'])
    data['items'] = [o for o in data['items'] if o.get('metadata', {}).get('namespace') in namespaces]
selector_keys = {k for o in data['items'] if o['kind'] == 'Deployment' for k in o['spec']['selector']['matchLabels']}
for obj in data['items']:
    if obj['kind'] == 'Pod':
        obj['metadata'].pop('name', None)
        obj['metadata']['labels'] = {k: v for k, v in obj['metadata'].get('labels', {}).items() if k in selector_keys}
    if obj['kind'] == 'Node':
        obj['status']['conditions'] = [c for c in obj['status'].get('conditions', []) if c.get('type') == 'Ready']
print(json.dumps(compact(data), separators=(',', ':')))
"""
    )
    return f"kubectl get {resources} -A -o json | python3 -c {shlex.quote(script)}"


def oracle_service_query(resources: str, params=None) -> str:
    """Keep Service/Ingress/MetalLB diagnostic fields within the MCP observation budget."""
    discovery = "scope = ['-A']\n"
    if params is not None:
        discovery = f"""
requested_name, requested_namespace = {params.service_name!r}, {params.namespace!r}
if requested_name:
    namespace = requested_namespace or 'default'
else:
    refs = []
    ingresses = json.loads(subprocess.check_output(['kubectl', 'get', 'ingress', '-A', '-o', 'json']))
    for obj in ingresses['items']:
        for rule in obj['spec'].get('rules', []):
            for path in rule.get('http', {{}}).get('paths', []):
                name = path.get('backend', {{}}).get('service', {{}}).get('name')
                if name:
                    refs.append((obj['metadata']['namespace'], name))
    if not refs:
        pools = json.loads(subprocess.check_output(['kubectl', 'get', 'inferencepool', '-A', '-o', 'json']))
        for obj in pools['items']:
            ref = obj['spec'].get('endpointPickerRef', {{}})
            if ref.get('name') and ref.get('kind', 'Service') == 'Service':
                refs.append((obj['metadata']['namespace'], ref['name']))
    namespace, _ = min(ref for ref in refs if not requested_namespace or ref[0] == requested_namespace)
scope = ['-n', namespace]
"""
    script = (
        "import json, subprocess\n"
        + discovery
        + f"data = json.loads(subprocess.check_output(['kubectl', 'get', {resources!r}, *scope, '-o', 'json']))\n"
        + "\nkeys = set('kind items metadata name namespace labels deletionTimestamp spec selector matchLabels template containers ports containerPort targetPort protocol port type replicas ingressClassName rules http paths path backend service ipAddressPools ipAddressPoolSelectors status podIP conditions ready endpoints addresses loadBalancer ingress ip'.split())"
        + _COMPACT_DICT_FILTER
        + """data = compact(data)
selector_keys = {k for o in data['items'] if o['kind'] == 'Service' for k in o['spec'].get('selector', {})}
for obj in data['items']:
    kind = obj['kind']
    meta = obj.get('metadata', {})
    if kind == 'Pod':
        meta.pop('name', None)
        meta['labels'] = {k: v for k, v in meta.get('labels', {}).items() if k in selector_keys}
        obj['status'] = {'podIP': obj.get('status', {}).get('podIP'), 'conditions': [c for c in obj.get('status', {}).get('conditions', []) if c.get('type') == 'Ready']}
        obj['spec'] = {'containers': [{'ports': c.get('ports', [])} for c in obj['spec']['containers']]}
    elif kind == 'EndpointSlice':
        meta.pop('name', None)
        meta['labels'] = {'kubernetes.io/service-name': meta.get('labels', {}).get('kubernetes.io/service-name')}
        obj['endpoints'] = [{'addresses': e.get('addresses', []), 'conditions': {'ready': e.get('conditions', {}).get('ready')}} for e in obj.get('endpoints') or []]
    else:
        meta.pop('labels', None)
    if kind == 'Deployment':
        obj['spec'] = {'replicas': obj['spec'].get('replicas', 1), 'template': {'metadata': {'labels': obj['spec']['template']['metadata'].get('labels', {})}}}
        obj.pop('status', None)
print(json.dumps(data, separators=(',', ':')))
"""
    )
    return f"python3 -c {shlex.quote(script)}"


def oracle_items(output: str, kind: str) -> list[dict]:
    """Return objects of ``kind`` from a compact-JSON oracle query output."""
    return [obj for obj in json.loads(output)["items"] if obj["kind"] == kind]


def oracle_pod_ready(pod: dict) -> bool:
    """Whether a Pod in compact-JSON output is non-terminating and Ready."""
    return not pod["metadata"].get("deletionTimestamp") and any(
        c.get("type") == "Ready" and c.get("status") == "True"
        for c in pod.get("status", {}).get("conditions", [])
    )


def oracle_matching_services(output: str, params) -> list[dict]:
    """Return Services with selectors matching ``params.service_name`` / ``params.namespace``."""
    return [
        svc
        for svc in oracle_items(output, "Service")
        if (not params.service_name or svc["metadata"]["name"] == params.service_name)
        and (not params.namespace or svc["metadata"]["namespace"] == params.namespace)
        and svc["spec"].get("selector")
    ]


def oracle_service_slices(output: str, service: dict) -> list[dict]:
    """Return EndpointSlices belonging to ``service``."""
    meta = service["metadata"]
    return [
        obj
        for obj in oracle_items(output, "EndpointSlice")
        if obj["metadata"]["namespace"] == meta["namespace"]
        and obj["metadata"].get("labels", {}).get("kubernetes.io/service-name")
        == meta["name"]
    ]


def oracle_port_mismatches(output: str, params) -> list[tuple[dict, dict, int, int]]:
    """Return ``(service, pod, target_port, declared_port)`` tuples with mismatched targetPorts."""
    matches = []
    for svc in oracle_matching_services(output, params):
        selector = svc["spec"]["selector"]
        service_port = svc["spec"]["ports"][0]
        target = service_port.get("targetPort")
        if not isinstance(target, int):
            continue
        for pod in oracle_items(output, "Pod"):
            if pod["metadata"]["namespace"] != svc["metadata"]["namespace"]:
                continue
            labels = pod["metadata"].get("labels", {})
            declared = [
                port
                for container in pod["spec"]["containers"]
                for port in container.get("ports", [])
                if port.get("protocol", "TCP") == "TCP"
            ]
            ports = [p["containerPort"] for p in declared]
            named = next(
                (
                    p["containerPort"]
                    for p in declared
                    if p.get("name") == service_port.get("name") and p.get("name")
                ),
                None,
            )
            if not (
                oracle_pod_ready(pod)
                and all(labels.get(k) == v for k, v in selector.items())
                and ports
                and (target != named if named is not None else target not in ports)
            ):
                continue
            ip = pod["status"].get("podIP")
            if any(
                any(p.get("port") == target for p in s.get("ports", []))
                and any(
                    ip in ep.get("addresses", [])
                    and ep.get("conditions", {}).get("ready") is True
                    for ep in s.get("endpoints", [])
                )
                for s in oracle_service_slices(output, svc)
            ):
                matches.append((svc, pod, target, named or ports[0]))
    return matches


def oracle_port_probe(output: str, params) -> tuple[dict, dict, int, int] | None:
    """Pick the Pod and ports to probe: a mismatched Pod, else any Ready selected Pod.

    The fallback lets a healthy Service complete the probe on its resolved
    targetPort, so the reference diagnosis observes and rejects it.
    """
    mismatches = oracle_port_mismatches(output, params)
    if mismatches:
        return mismatches[0]
    for svc in oracle_matching_services(output, params):
        service_port = svc["spec"]["ports"][0]
        target = service_port.get("targetPort", service_port.get("port"))
        for pod in oracle_items(output, "Pod"):
            labels = pod["metadata"].get("labels", {})
            if not (
                pod["metadata"]["namespace"] == svc["metadata"]["namespace"]
                and oracle_pod_ready(pod)
                and pod["status"].get("podIP")
                and all(labels.get(k) == v for k, v in svc["spec"]["selector"].items())
            ):
                continue
            named = {
                p["name"]: p["containerPort"]
                for c in pod["spec"]["containers"]
                for p in c.get("ports", [])
                if p.get("name") and p.get("protocol", "TCP") == "TCP"
            }
            port = named.get(target) if isinstance(target, str) else target
            if isinstance(port, int):
                return svc, pod, port, port
    return None


def oracle_selector_mismatch(output: str, params) -> bool:
    """Whether a Service selector differs from a running Deployment's labels by one entry."""
    pods = oracle_items(output, "Pod")
    deployments = oracle_items(output, "Deployment")
    for svc in oracle_matching_services(output, params):
        namespace = svc["metadata"]["namespace"]
        selector = svc["spec"]["selector"]
        if any(
            d["metadata"]["namespace"] == namespace
            and all(
                d["spec"]["template"]["metadata"].get("labels", {}).get(k) == v
                for k, v in selector.items()
            )
            for d in deployments
        ):
            continue
        local = [p for p in pods if p["metadata"]["namespace"] == namespace]
        if any(
            all(
                p["metadata"].get("labels", {}).get(k) == v for k, v in selector.items()
            )
            for p in local
        ) or any(s.get("endpoints") for s in oracle_service_slices(output, svc)):
            continue
        for deploy in deployments:
            spec = deploy["spec"]
            labels = spec["template"]["metadata"].get("labels", {})
            if not (
                deploy["metadata"]["namespace"] == namespace
                and spec.get("replicas", 1) > 0
                and sum(labels.get(k) != v for k, v in selector.items()) == 1
            ):
                continue
            if any(
                oracle_pod_ready(p)
                and all(
                    p["metadata"].get("labels", {}).get(k) == v
                    for k, v in labels.items()
                )
                for p in local
            ):
                return True
    return False
