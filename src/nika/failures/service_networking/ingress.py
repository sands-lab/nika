"""Ingress controller rate-policy failures."""

from __future__ import annotations

import json
import shlex
from urllib.parse import urlsplit

from nika.failures.base import CustomProbes, FailureDomain
from nika.failures.support.kubernetes.ingress import IngressFailure, IngressParams
from nika.failures.support.kubernetes.objects import (
    LAST_APPLIED,
    edit_spec,
    restore_spec,
)
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    OracleStep,
    contains,
    shell,
)

RATE_ANNOTATION = "nginx.ingress.kubernetes.io/limit-rpm"


def workload_routes(net_env):
    """Declared API-client routes and conservative per-path request rates."""
    routes = {}
    for process in net_env.business_workload().processes:
        if process.app != "api_client" or "--body" in process.args:
            continue
        args = process.args
        workers = int(args[args.index("--workers") + 1]) if "--workers" in args else 1
        every = args[args.index("--every") + 1] if "--every" in args else "2-6"
        interval = max(float(value) for value in every.split("-"))
        for url in args:
            if url.startswith("http://"):
                parsed = urlsplit(url)
                routes[(parsed.netloc, parsed.path)] = (
                    process.node,
                    url,
                    60 * workers / interval,
                )
    return routes


def _matching_routes(spec, routes):
    for rule in spec.get("rules", []):
        for path in rule.get("http", {}).get("paths", []):
            route = routes.get((rule.get("host", ""), path.get("path", "/")))
            if route:
                yield route


class IngressRateLimitMisconfig(IngressFailure):
    """An ingress-nginx request-rate annotation undersizes application demand.

    The default burst multiplier is five; requests beyond the per-client
    bucket return 503. Minute limits reproduce this for low-rate workloads.
    Sources: ingress-nginx, Rate Limiting annotations,
    https://kubernetes.github.io/ingress-nginx/user-guide/nginx-configuration/annotations/#rate-limiting
    and NGINX's leaky-bucket request limiter,
    https://nginx.org/en/docs/http/ngx_http_limit_req_module.html
    """

    failure_domain = FailureDomain.SERVICE_NETWORKING
    root_cause_name = "k8s_ingress_rate_limit_misconfig"
    description = "A Kubernetes Ingress request-rate limit is below application demand."
    symptom_desc = "Application requests intermittently return HTTP 503."
    symptom_probe = "custom"
    symptom_class = "degradation"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.validation.symptom import ingress_probes as probes

        return CustomProbes(
            baseline=probes.ingress_rate_baseline, symptom=probes.ingress_rate_limited
        )

    TAGS = ["kubernetes", "k3s", "ingress"]
    COMPATIBLE_COLUMNS = frozenset({"k8s_lab"})
    INCOMPATIBLE_SCENARIOS = {
        "llmd_lab": "Business traffic uses AgentGateway, not ingress-nginx."
    }
    RECORDED_ATTRS = (*IngressFailure.RECORDED_ATTRS, "limit_rpm")

    @classmethod
    def targets(cls, net_env):
        routes = workload_routes(net_env)
        return sorted(
            ref
            for ref, spec in net_env.kubernetes_ingresses.items()
            if any(_matching_routes(spec, routes))
        )

    def select_target(self, params=None):
        # Symptom probes call this without arguments before and after injection.
        obj = self.live_ingress(params or self._resolved_params)
        k8s = self.runtime.lab_api
        control = self.control_node()
        classes = {
            obj["metadata"]["name"]
            for obj in k8s.kubectl_json(control, "get ingressclass").get("items", [])
            if obj["spec"].get("controller") == "k8s.io/ingress-nginx"
        }
        if obj["spec"].get("ingressClassName") in classes:
            for route in _matching_routes(obj["spec"], workload_routes(self.net_env)):
                return obj, route
        raise ValueError(
            f"Ingress {self.ingress_ref} has no ingress-nginx route carrying the declared HTTP workload."
        )

    def root_cause_resources(self, params: IngressParams):
        return [self.ingress_resource(params)]

    def oracle_playbook(self, params: IngressParams) -> OraclePlaybook:
        control = self.control_node(params)
        routes = workload_routes(self.net_env)
        projection = f"""
import json, sys
data = json.load(sys.stdin)
for obj in data['items']:
    meta = obj['metadata']
    annotation = meta.get('annotations', {{}}).get({RATE_ANNOTATION!r})
    annotations = {{{RATE_ANNOTATION!r}: annotation}} if annotation is not None else {{}}
    obj['metadata'] = {{'name': meta['name'], 'namespace': meta['namespace'], 'annotations': annotations}}
    obj.pop('status', None)
print(json.dumps(data, separators=(',', ':')))
"""

        def limited_routes(output):
            found = []
            for obj in json.loads(output)["items"]:
                annotation = (
                    obj["metadata"].get("annotations", {}).get(RATE_ANNOTATION, "")
                )
                if not annotation.isdigit():
                    continue
                for route in _matching_routes(obj["spec"], routes):
                    if 0 < int(annotation) < route[2]:
                        found.append((route, int(annotation)))
            return found

        def observed_route(outputs):
            policy = outputs["ingress_policy"]
            limited = limited_routes(policy)
            if limited:
                return limited[0]
            # Run both observations on a live workload route even when no
            # annotation is undersized. Missing routes remain inconclusive.
            for obj in json.loads(policy)["items"]:
                for route in _matching_routes(obj["spec"], routes):
                    return route, 0
            raise ValueError("No live Ingress matches the application workload")

        def burst_args(outputs):
            (client, url, _), limit = observed_route(outputs)
            requests = 4 * (5 * limit + 1) if limit else 1
            script = f"""
import collections, concurrent.futures, json, urllib.request, urllib.error
def request(_):
    try:
        with urllib.request.urlopen({url!r}, timeout=3) as response:
            response.read()
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except Exception:
        return 0
with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
    print(json.dumps(dict(collections.Counter(pool.map(request, range({requests}))))))
"""
            return {
                "host_name": client,
                "command": f"python3 -c {shlex.quote(script)}",
                "timeout": 90,
            }

        def log_args(outputs):
            (_, url, _), _ = observed_route(outputs)
            return {
                "host_name": control,
                "command": "kubectl logs -n ingress-nginx -l app.kubernetes.io/component=controller --since=180s --tail=1000 "
                f"| grep -F {shlex.quote(urlsplit(url).path)} | grep 'limiting requests' | tail -10",
                "timeout": 30,
            }

        return OraclePlaybook(
            finding="The Ingress minute-rate limit is below declared application demand. NGINX rejects requests on that route with its rate limiter.",
            steps=[
                shell(
                    control,
                    f"kubectl get ingress -A -o json | python3 -c {shlex.quote(projection)}",
                    "Read rate-limit annotations on Ingress routes used by application clients.",
                    Check(
                        "A live Ingress limit is positive but below the declared request rate for its route.",
                        lambda o: bool(limited_routes(o)),
                    ),
                    evidence=True,
                    save_as="ingress_policy",
                    timeout=30,
                ),
                OracleStep(
                    "Send an HTTP burst from the application's client to the observed limited route.",
                    "exec_shell",
                    burst_args,
                    Check(
                        "Some HTTP requests return 503.",
                        lambda o: json.loads(o).get("503", 0) > 0,
                    ),
                    attempts=3,
                ),
                OracleStep(
                    "Read the controller's rate-limiter diagnostics for the application path.",
                    "exec_shell",
                    log_args,
                    contains(
                        r"limiting requests.*by zone",
                        "NGINX reports rate-limiter rejection on this route, distinguishing rate policy from unavailable backends or a wrong IngressClass.",
                    ),
                    evidence=True,
                    attempts=12,
                ),
            ],
        )

    def inject_fault(self, params):
        obj, (_, _, requests_per_minute) = self.select_target(params)
        annotations = obj["metadata"].get("annotations") or {}
        if any(
            key.startswith("nginx.ingress.kubernetes.io/limit-") for key in annotations
        ):
            raise ValueError("The selected Ingress already has a rate policy.")
        self._original = obj
        # Four times below the declared rate at the longest inter-round interval.
        self.limit_rpm = max(1, int(requests_per_minute / 4))
        edit_spec(
            self.runtime.lab_api,
            self.control_node(params),
            obj,
            lambda spec: None,
            annotations={RATE_ANNOTATION: str(self.limit_rpm)},
        )
        self.record_k8s_object(
            "ingress", obj["metadata"]["name"], namespace=obj["metadata"]["namespace"]
        )

    def verify_fault(self, params):
        def check():
            obj = self.live_ingress(params)
            annotations = obj["metadata"].get("annotations") or {}
            applied = annotations.get(LAST_APPLIED)
            consistent = not applied or json.loads(applied)["metadata"][
                "annotations"
            ].get(RATE_ANNOTATION) == str(self.limit_rpm)
            return annotations.get(RATE_ANNOTATION) == str(
                self.limit_rpm
            ) and consistent, {
                "ingress": self.ingress_ref,
                "limit_rpm": self.limit_rpm,
                "last_applied_consistent": consistent,
            }

        return self.poll_verify(check)

    def recover_fault(self, params):
        from nika.validation.symptom.ingress_probes import ingress_rate_baseline

        original = getattr(self, "_original", None)
        if original is None:
            return {"verified": False, "details": {"error": "No saved Ingress."}}
        restore_spec(
            self.runtime.lab_api,
            self.control_node(params),
            original,
            annotation_keys=(RATE_ANNOTATION,),
        )
        ok, details = ingress_rate_baseline(self, params)
        restored = self.live_ingress(params)["metadata"].get("annotations") or {}
        original_annotations = original["metadata"].get("annotations") or {}
        annotations_restored = RATE_ANNOTATION not in restored and restored.get(
            LAST_APPLIED
        ) == original_annotations.get(LAST_APPLIED)
        return {
            "verified": ok and annotations_restored,
            "details": {**details, "annotations_restored": annotations_restored},
        }
