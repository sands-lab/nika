"""Kubernetes service-forwarding failure implementations."""

from __future__ import annotations

from typing import Any, ClassVar

from pydantic import Field

from nika.failures.base import CustomProbes, FailureDomain
from nika.failures.service_networking.kubernetes_helpers import (
    DEFAULT_PROBE_SERVICE,
    METALLB_NAMESPACE,
    _as_port,
    _ServiceTargetParams,
    clusterip_broken_oracle_playbook,
    service_target_port_oracle_playbook,
)
from nika.failures.support.benchmark_targets import choice, k8s_control_node
from nika.failures.support.kubernetes.base import K8sFailure, K8sParams
from nika.failures.support.kubernetes.ingress import IngressFailure, IngressParams
from nika.failures.support.kubernetes.node_filter import DropSpec, NodeFilter
from nika.failures.support.kubernetes.node_filter_base import NodeFilterK8sFailure
from nika.failures.support.kubernetes.objects import (
    DEFAULT_PROBE_NAMESPACE,
    control_node_root_cause,
    edit_spec,
    restore_spec,
    restore_specs_and_poll,
    selected_service,
)
from nika.failures.support.kubernetes.oracle_query import (
    oracle_items,
    oracle_selector_mismatch,
    oracle_service_query,
)
from nika.failures.support.oracle import (
    Check,
    OraclePlaybook,
    shell,
)
from nika.utils.logger import system_logger

logger = system_logger


class ClusterIPRoutingBrokenParams(K8sParams):
    """Parameters for breaking ClusterIP Service routing on one node."""

    node_name: str = Field(
        default="",
        description=(
            "k3s node device whose Service dataplane is broken. "
            "Defaults to the first non-control-plane cluster node."
        ),
    )
    service_name: str = Field(
        default="",
        description=(
            "Restrict the fault to a single Service's ClusterIP. "
            "When omitted, the whole Service CIDR is blocked, so every "
            "ClusterIP Service (in-cluster DNS included) fails on that node."
        ),
    )
    namespace: str = Field(
        default="",
        description="Namespace of `service_name`; ignored in Service-CIDR mode.",
    )
    service_cidr: str = Field(
        default="",
        description="Override the discovered Service CIDR (e.g. 10.43.0.0/16).",
    )


class ClusterIPRoutingBroken(NodeFilterK8sFailure):
    failure_domain = FailureDomain.SERVICE_NETWORKING
    symptom_probe = "custom"
    symptom_class = "unreachable"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.service_networking import k8s_probes as probes

        return CustomProbes(
            baseline=probes.clusterip_baseline, symptom=probes.clusterip_broken
        )

    root_cause_name = "k8s_clusterip_routing_broken"
    description = "Kubernetes ClusterIP forwarding is broken on a node."
    symptom_desc = (
        "Pods scheduled on one Kubernetes node cannot reach any ClusterIP Service, "
        "including in-cluster DNS, while direct pod-IP traffic from the same node "
        "still works. Services, endpoints and pods all report healthy, and the node "
        "stays Ready."
    )
    TAGS: ClassVar[list[str]] = ["kubernetes", "k3s", "kube_proxy"]

    Params = ClusterIPRoutingBrokenParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        k8s_nodes = ctx.roles.get("k8s_nodes") or []
        control = k8s_control_node(ctx)
        workers = sorted(node for node in k8s_nodes if node != control)
        return {"control_node": control, "node_name": choice(ctx.rng, workers, control)}

    def __init__(self, scenario_name: str | None = None, **kwargs: Any) -> None:
        super().__init__(scenario_name, **kwargs)
        self.blocked_target: str | None = None

    def _target_device(self, params: ClusterIPRoutingBrokenParams) -> str:
        return self._resolve_target_device(params, action_desc="break Service routing")

    def _block_target(self, params: ClusterIPRoutingBrokenParams, k8s: Any) -> str:
        control = self.control_node(params)
        if params.service_name:
            namespace = params.namespace or DEFAULT_PROBE_NAMESPACE
            cluster_ip = k8s.k8s_service_cluster_ip(
                control, params.service_name, namespace=namespace
            )
            if not cluster_ip:
                raise ValueError(
                    f"Service {namespace}/{params.service_name} has no ClusterIP "
                    "(headless or missing); nothing to block."
                )
            return cluster_ip
        return params.service_cidr or k8s.k8s_service_cidr(control)

    def _probe_plan(
        self, params: ClusterIPRoutingBrokenParams, k8s: Any
    ) -> dict[str, Any]:
        control = self.control_node(params)
        if params.service_name:
            service = params.service_name
            namespace = params.namespace or DEFAULT_PROBE_NAMESPACE
        else:
            service = DEFAULT_PROBE_SERVICE
            namespace = DEFAULT_PROBE_NAMESPACE

        plan: dict[str, Any] = {
            "probe_service": f"{namespace}/{service}",
            "cluster_ip": "",
            "service_port": None,
            "backend_address": "",
            "backend_port": None,
        }
        try:
            plan["cluster_ip"] = k8s.k8s_service_cluster_ip(
                control, service, namespace=namespace
            )
            ports = k8s.k8s_service_ports(control, service, namespace=namespace)
            addresses = k8s.k8s_service_endpoint_addresses(
                control, service, namespace=namespace
            )
        except Exception as exc:  # noqa: BLE001 - probing is best-effort
            plan["probe_error"] = str(exc)
            return plan

        if ports:
            plan["service_port"] = _as_port(ports[0].get("port"))
            plan["backend_port"] = _as_port(ports[0].get("target_port"))
        if addresses:
            plan["backend_address"] = addresses[0]
        return plan

    def root_cause_resources(self, params: ClusterIPRoutingBrokenParams):
        return self._node_root_cause_resources(params)

    def oracle_playbook(self, params: ClusterIPRoutingBrokenParams) -> OraclePlaybook:
        return clusterip_broken_oracle_playbook(
            self.control_node(params), self.cluster_nodes(), params
        )

    def inject_fault(self, params: ClusterIPRoutingBrokenParams) -> None:
        k8s = self.runtime.lab_api
        device = self._target_device(params)
        target = self._block_target(params, k8s)
        self.blocked_target = target

        if params.service_name:
            namespace = params.namespace or DEFAULT_PROBE_NAMESPACE
            self.k8s_namespace = namespace
            self.record_k8s_object("Service", params.service_name, namespace=namespace)
        else:
            self.record_k8s_object("ServiceCIDR", target)

        self._install_node_filter(device, [DropSpec(target)])

        k8s_node = k8s.k8s_device_for_node(
            self.control_node(params), device, devices=self.cluster_nodes()
        )
        logger.info(
            f"Blocked Service traffic to {target} on device {device} "
            f"(Kubernetes node {k8s_node}) using iptables: raw-table drops "
            "preempt kube-proxy DNAT, so ClusterIP Services fail while pod-IP "
            "traffic is unaffected."
        )

    def verify_fault(self, params: ClusterIPRoutingBrokenParams) -> dict:
        k8s = self.runtime.lab_api
        control = self.control_node(params)
        device = self._target_device(params)
        target = self.blocked_target or self._block_target(params, k8s)
        node_filter = NodeFilter(self.runtime, device)
        plan = self._probe_plan(params, k8s)

        def evaluate() -> tuple[bool, dict[str, Any]]:
            blocked = node_filter.blocked(target)
            rules_installed = bool(blocked.get("prerouting")) and bool(
                blocked.get("output")
            )

            cluster_ip = plan.get("cluster_ip") or ""
            service_port = plan.get("service_port")
            backend_address = plan.get("backend_address") or ""
            backend_port = plan.get("backend_port")

            clusterip_reachable: bool | None = None
            backend_reachable: bool | None = None
            if cluster_ip and service_port:
                clusterip_reachable = node_filter.tcp_reachable(
                    cluster_ip, service_port
                )
            if backend_address and backend_port:
                backend_reachable = node_filter.tcp_reachable(
                    backend_address, backend_port
                )

            # The Service object must still look healthy: a dataplane-only fault
            # is the whole diagnostic signature here.
            service_intact = True
            if params.service_name:
                service_intact = bool(
                    k8s.k8s_service_cluster_ip(
                        control,
                        params.service_name,
                        namespace=params.namespace or DEFAULT_PROBE_NAMESPACE,
                    )
                )

            details: dict[str, Any] = {
                "target_device": device,
                "blocked_target": target,
                "raw_prerouting_blocked": bool(blocked.get("prerouting")),
                "raw_output_blocked": bool(blocked.get("output")),
                "clusterip_reachable": clusterip_reachable,
                "backend_reachable": backend_reachable,
                "service_object_intact": service_intact,
                **plan,
            }
            if not rules_installed:
                details["ruleset"] = node_filter.rules_dump()[:1000]

            return rules_installed and service_intact, details

        return self._poll_filter_verify(
            evaluate,
            error_details={"target_device": device, "blocked_target": target},
        )

    def recheck_artifact(self, params: ClusterIPRoutingBrokenParams) -> dict:
        """Re-read the raw-table drops. Does not open a TCP connection."""
        device = self._target_device(params)
        target = self.blocked_target or self._block_target(params, self.runtime.lab_api)
        blocked = NodeFilter(self.runtime, device).blocked(target)
        present = bool(blocked.get("prerouting")) and bool(blocked.get("output"))
        return self._artifact_recheck_result(
            present=present,
            evidence={
                "target_device": device,
                "blocked_target": target,
                "raw_prerouting_blocked": bool(blocked.get("prerouting")),
                "raw_output_blocked": bool(blocked.get("output")),
            },
        )


class _ServiceSpecFailure(K8sFailure):
    """Shared base for Service spec misconfiguration faults."""

    symptom_probe = "custom"
    symptom_class = "unreachable"
    TAGS: ClassVar[list[str]] = ["kubernetes", "k3s"]
    RECORDED_ATTRS = (*K8sFailure.RECORDED_ATTRS, "service_ref")
    BENCHMARK_TARGETS = "canonical"

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return {"control_node": k8s_control_node(ctx)}

    def __init__(self, scenario_name: str | None = None, **kwargs: Any) -> None:
        super().__init__(scenario_name, **kwargs)
        self.service_ref: str | None = None

    def _service(self, params: _ServiceTargetParams) -> tuple[str, str]:
        return selected_service(
            self.runtime.lab_api,
            self.control_node(params),
            params.service_name,
            params.namespace,
        )

    def root_cause_resources(self, params: _ServiceTargetParams):
        # The Service object is not a catalog resource; the cluster that
        # serves it is localized at its control-plane node.
        return control_node_root_cause(self, params)


class ServiceTargetPortMismatchParams(_ServiceTargetParams):
    """Parameters for pointing a Service at a port its Pods do not serve."""


class ServiceTargetPortMismatch(_ServiceSpecFailure):
    """A Service's ``targetPort`` no longer matches the port its Pods serve.

    The Service keeps its selector, so its endpoints list every Ready Pod,
    but each endpoint carries the wrong port and connections to it are
    refused. Traffic that reaches the Service through its ClusterIP or an
    Ingress fails; the Pods themselves answer on their own port. See
    "Debug Services" in the Kubernetes documentation:
    https://kubernetes.io/docs/tasks/debug/debug-application/debug-service/
    """

    failure_domain = FailureDomain.SERVICE_NETWORKING

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.support.kubernetes import probes

        return CustomProbes(
            baseline=probes.target_port_baseline, symptom=probes.target_port_broken
        )

    root_cause_name = "k8s_service_target_port_mismatch"
    description = "A Kubernetes Service forwards to a port its Pods do not serve."
    Params = ServiceTargetPortMismatchParams

    def oracle_playbook(
        self, params: ServiceTargetPortMismatchParams
    ) -> OraclePlaybook:
        return service_target_port_oracle_playbook(self.control_node(params), params)

    def inject_fault(self, params: ServiceTargetPortMismatchParams):
        k8s = self.runtime.lab_api
        control = self.control_node(params)
        namespace, name = self._service(params)
        service = k8s.kubectl_json(control, f"get service {name} -n {namespace}")
        self._original = service
        port = service["spec"]["ports"][0]
        target = _as_port(port.get("targetPort"))
        used = set()
        if target is None:
            selector = service["spec"].get("selector") or {}
            if not selector:
                raise ValueError(f"Service {namespace}/{name} has no selector.")
            labels = ",".join(
                f"{key}={value}" for key, value in sorted(selector.items())
            )
            pods = k8s.kubectl_json(control, f"get pods -n {namespace} -l {labels}")
            used.update(
                int(item["containerPort"])
                for pod in pods.get("items", [])
                for container in pod["spec"].get("containers", [])
                for item in container.get("ports", [])
            )
            target = int(port["port"])
        else:
            used.add(target)
        # The common slip: the Service port typed where the Pod port belongs.
        wrong = int(port["port"]) if int(port["port"]) != target else target + 1
        while wrong in used or wrong > 65535:
            wrong = wrong % 65535 + 1

        def edit(spec: dict) -> None:
            spec["ports"][0]["targetPort"] = wrong

        edit_spec(k8s, control, service, edit)
        self.service_ref = f"{namespace}/{name}"
        self.wrong_target_port = wrong
        self.record_k8s_object("service", name, namespace=namespace)
        logger.info(f"Set targetPort {wrong} on Service {self.service_ref}.")

    def _target_port(self, params) -> int | str:
        namespace, name = (self.service_ref or "/").split("/", 1)
        value = self.runtime.lab_api.kubectl_jsonpath(
            self.control_node(params),
            f"service {name}",
            "{.spec.ports[0].targetPort}",
            namespace=namespace,
        )
        parsed = _as_port(value)
        return parsed if parsed is not None else value

    def verify_fault(self, params: ServiceTargetPortMismatchParams) -> dict:
        wrong = getattr(self, "wrong_target_port", None)
        return self.poll_verify(
            lambda: (
                wrong is not None and self._target_port(params) == wrong,
                {"service": self.service_ref, "wrong_target_port": wrong},
            )
        )

    def recover_fault(self, params: ServiceTargetPortMismatchParams) -> dict:
        from nika.failures.support.kubernetes.probes import target_port_baseline

        original = getattr(self, "_original", None)

        def check():
            assert original is not None
            port = original["spec"]["ports"][0]["targetPort"]
            healthy, details = target_port_baseline(self, params)
            return self._target_port(params) == port and healthy, {
                "service": self.service_ref,
                **details,
            }

        return restore_specs_and_poll(
            self,
            params,
            original,
            missing_error="No original Service.",
            check_restored=check,
        )


class ServiceSelectorMismatchParams(_ServiceTargetParams):
    """Parameters for pointing a Service selector away from its Pods' labels."""


class ServiceSelectorMismatch(_ServiceSpecFailure):
    """A Service's selector no longer matches the labels on its Pods.

    A Deployment rollout can rename a label without updating the Service, so
    the Service has no endpoints. Traffic to it fails; the Pods stay Running
    and Ready. See "Debug Services" in the Kubernetes documentation:
    https://kubernetes.io/docs/tasks/debug/debug-application/debug-service/
    """

    failure_domain = FailureDomain.SERVICE_NETWORKING

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.service_networking import k8s_probes as probes
        from nika.failures.support.kubernetes.probes import target_port_baseline

        return CustomProbes(
            baseline=target_port_baseline, symptom=probes.selector_broken
        )

    root_cause_name = "k8s_service_selector_mismatch"
    description = "A Kubernetes Service selector no longer matches its Pods' labels."
    Params = ServiceSelectorMismatchParams

    def oracle_playbook(self, params: ServiceSelectorMismatchParams) -> OraclePlaybook:
        return OraclePlaybook(
            finding="The Service selector differs from the running workload's Pod labels. Ready Pods exist, but none match and the Service has no endpoints.",
            steps=[
                shell(
                    self.control_node(params),
                    oracle_service_query(
                        "services,pods,deployments,endpointslices", params
                    ),
                    "Compare the Service selector, Deployment template labels, Ready Pods, and EndpointSlices.",
                    Check(
                        "The selector differs by one workload label and selects no Pods, despite running Ready replicas. Empty endpoints therefore indicate a selector mismatch.",
                        lambda o: oracle_selector_mismatch(o, params),
                    ),
                    evidence=True,
                    attempts=12,
                    timeout=30,
                )
            ],
        )

    def inject_fault(self, params: ServiceSelectorMismatchParams):
        k8s = self.runtime.lab_api
        control = self.control_node(params)
        namespace, name = self._service(params)
        service = k8s.kubectl_json(control, f"get service {name} -n {namespace}")
        self._original = service
        selector = dict((service.get("spec") or {}).get("selector") or {})
        if not selector:
            raise ValueError(f"Service {namespace}/{name} has no selector.")
        key = min(selector)
        wrong = {**selector, key: f"{selector[key]}-v2"}

        def edit(spec: dict) -> None:
            spec["selector"] = dict(wrong)

        edit_spec(k8s, control, service, edit)
        self.service_ref = f"{namespace}/{name}"
        self.wrong_selector = wrong
        self.record_k8s_object("service", name, namespace=namespace)
        logger.info(f"Updated selector on Service {self.service_ref}.")

    def _selector(self, params) -> dict[str, str]:
        namespace, name = (self.service_ref or "/").split("/", 1)
        service = self.runtime.lab_api.kubectl_json(
            self.control_node(params), f"get service {name} -n {namespace}"
        )
        return dict((service.get("spec") or {}).get("selector") or {})

    def verify_fault(self, params: ServiceSelectorMismatchParams) -> dict:
        wrong = getattr(self, "wrong_selector", None)
        return self.poll_verify(
            lambda: (
                wrong is not None and self._selector(params) == wrong,
                {"service": self.service_ref, "selector": wrong},
            )
        )

    def recover_fault(self, params: ServiceSelectorMismatchParams) -> dict:
        from nika.failures.support.kubernetes.probes import target_port_baseline

        original = getattr(self, "_original", None)

        def check():
            assert original is not None
            healthy, details = target_port_baseline(self, params)
            restored = self._selector(params) == original["spec"]["selector"]
            return restored and healthy, {"service": self.service_ref, **details}

        return restore_specs_and_poll(
            self,
            params,
            original,
            missing_error="No original Service.",
            check_restored=check,
        )


class LoadBalancerAdvertisementMissingParams(K8sParams):
    """Parameters for leaving MetalLB's address pool without an advertisement."""


class LoadBalancerAdvertisementMissing(K8sFailure):
    """MetalLB's advertisement names an address pool that does not exist.

    MetalLB still assigns LoadBalancer IPs from the real pool, but announces
    an address only for pools that a BGPAdvertisement or L2Advertisement
    selects, so every speaker withdraws the service addresses. BGP sessions,
    when present, stay up; in L2 mode the speakers stop answering ARP.
    Clients outside the cluster lose the LoadBalancer IPs. See MetalLB's
    "Configuration" guide:
    https://metallb.universe.tf/configuration/
    """

    failure_domain = FailureDomain.SERVICE_NETWORKING
    symptom_probe = "custom"
    symptom_class = "unreachable"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.service_networking import k8s_probes as probes

        return CustomProbes(
            baseline=probes.lb_advertisement_baseline,
            symptom=probes.lb_advertisement_withdrawn,
        )

    root_cause_name = "lb_advertisement_missing"
    description = "The load balancer announces no route for its service addresses."
    TAGS: ClassVar[list[str]] = ["kubernetes", "k3s", "metallb"]
    Params = LoadBalancerAdvertisementMissingParams
    BENCHMARK_TARGETS = "canonical"
    # Pool name an advertisement references after a rename that missed it.
    UNDEFINED_POOL = "ingress-pool"
    _ADVERTISEMENTS = (
        ("bgpadvertisements", "BGPAdvertisement"),
        ("l2advertisements", "L2Advertisement"),
    )

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return {"control_node": k8s_control_node(ctx)}

    def root_cause_resources(self, params: LoadBalancerAdvertisementMissingParams):
        return control_node_root_cause(self, params)

    def oracle_playbook(
        self, params: LoadBalancerAdvertisementMissingParams
    ) -> OraclePlaybook:
        def unadvertised(output):
            pools = oracle_items(output, "IPAddressPool")
            names = {p["metadata"]["name"] for p in pools}
            ads = [
                *oracle_items(output, "BGPAdvertisement"),
                *oracle_items(output, "L2Advertisement"),
            ]
            allocated = any(
                s["spec"].get("type") == "LoadBalancer"
                and any(
                    i.get("ip")
                    for i in s.get("status", {})
                    .get("loadBalancer", {})
                    .get("ingress", [])
                )
                for s in oracle_items(output, "Service")
            )
            return bool(names and ads and allocated) and all(
                a["spec"].get("ipAddressPools")
                and not set(a["spec"]["ipAddressPools"]) & names
                and not a["spec"].get("ipAddressPoolSelectors")
                for a in ads
            )

        return OraclePlaybook(
            finding="MetalLB allocates LoadBalancer addresses, but every advertisement references nonexistent pools, so no real address pool is advertised.",
            steps=[
                shell(
                    self.control_node(params),
                    oracle_service_query(
                        "ipaddresspools.metallb.io,bgpadvertisements.metallb.io,l2advertisements.metallb.io,services"
                    ),
                    "Compare MetalLB advertisement references with real pools and allocated LoadBalancer addresses.",
                    Check(
                        "LoadBalancer IPs and pools exist, but every advertisement selects nonexistent pools. This identifies advertisement configuration rather than IP allocation or a BGP session failure.",
                        unadvertised,
                    ),
                    evidence=True,
                    attempts=6,
                    timeout=30,
                )
            ],
        )

    def _advertisements(self, params) -> list[dict[str, Any]]:
        k8s = self.runtime.lab_api
        control = self.control_node(params)
        items = []
        for resource, kind in self._ADVERTISEMENTS:
            payload = k8s.kubectl_json(
                control, f"get {resource} -n {METALLB_NAMESPACE}"
            )
            for item in payload.get("items", []):
                item["kind"] = item.get("kind") or kind
                items.append(item)
        return items

    def _pools(self, params) -> set[str]:
        items = self.runtime.lab_api.kubectl_json(
            self.control_node(params), f"get ipaddresspools -n {METALLB_NAMESPACE}"
        ).get("items", [])
        return {item["metadata"]["name"] for item in items}

    def inject_fault(self, params: LoadBalancerAdvertisementMissingParams):
        k8s = self.runtime.lab_api
        control = self.control_node(params)
        advertisements = self._advertisements(params)
        if not advertisements:
            raise ValueError("MetalLB has no advertisement to change.")
        if self.UNDEFINED_POOL in self._pools(params):
            raise ValueError(f"MetalLB pool {self.UNDEFINED_POOL!r} already exists.")
        self._originals = advertisements

        def edit(spec: dict) -> None:
            spec["ipAddressPools"] = [self.UNDEFINED_POOL]
            spec.pop("ipAddressPoolSelectors", None)

        for advertisement in advertisements:
            edit_spec(k8s, control, advertisement, edit)
            self.record_k8s_object(
                advertisement["kind"].lower(),
                advertisement["metadata"]["name"],
                namespace=METALLB_NAMESPACE,
            )
        logger.info("Pointed MetalLB advertisements at an undefined pool.")

    def _advertised_pools(self, params) -> set[str]:
        pools = self._pools(params)
        advertised = set()
        for advertisement in self._advertisements(params):
            spec = advertisement.get("spec") or {}
            named = spec.get("ipAddressPools")
            if named:
                advertised |= set(named) & pools
            elif not spec.get("ipAddressPoolSelectors"):
                advertised |= pools  # no pool named or selected: every pool
            else:
                advertised.add("selected-by-label")
        return advertised

    def verify_fault(self, params: LoadBalancerAdvertisementMissingParams) -> dict:
        def check():
            advertised = self._advertised_pools(params)
            return not advertised, {"advertised_pools": sorted(advertised)}

        return self.poll_verify(check)

    def recover_fault(self, params: LoadBalancerAdvertisementMissingParams) -> dict:
        from nika.failures.service_networking.k8s_probes import (
            lb_advertisement_baseline,
        )

        def check():
            advertised = self._advertised_pools(params)
            healthy, details = lb_advertisement_baseline(self, params)
            return bool(advertised) and healthy, {
                "pools": sorted(advertised),
                **details,
            }

        return restore_specs_and_poll(
            self,
            params,
            getattr(self, "_originals", []),
            missing_error="No saved advertisements.",
            check_restored=check,
        )


class IngressClassMismatch(IngressFailure):
    """An Ingress references an IngressClass that no longer exists.

    A controller migration can rename the class without updating an Ingress.
    The controller ignores its routes, returning its default 404, while the
    backend Services and Pods remain healthy. Kubernetes defines the class
    reference in its IngressClass documentation:
    https://kubernetes.io/docs/concepts/services-networking/ingress/#ingress-class
    """

    failure_domain = FailureDomain.SERVICE_NETWORKING
    symptom_probe = "custom"
    symptom_class = "unreachable"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.service_networking import k8s_probes as probes

        return CustomProbes(
            baseline=probes.ingress_class_baseline, symptom=probes.ingress_class_broken
        )

    root_cause_name = "k8s_ingress_class_mismatch"
    description = "A Kubernetes Ingress references an undefined IngressClass."
    symptom_desc = "Requests for application paths return HTTP 404."
    TAGS: ClassVar[list[str]] = ["kubernetes", "k3s", "ingress"]

    def root_cause_resources(self, params: IngressParams):
        return [self.ingress_resource(params)]

    def oracle_playbook(self, params: IngressParams) -> OraclePlaybook:
        def undefined_class(output):
            classes = oracle_items(output, "IngressClass")
            names = {obj["metadata"]["name"] for obj in classes}
            for ingress in oracle_items(output, "Ingress"):
                value = ingress["spec"].get("ingressClassName")
                if not value or value in names or not names:
                    continue
                backends = {
                    path["backend"].get("service", {}).get("name")
                    for rule in ingress["spec"].get("rules", [])
                    for path in rule.get("http", {}).get("paths", [])
                }
                if any(
                    obj["metadata"]["namespace"] == ingress["metadata"]["namespace"]
                    and obj["metadata"]
                    .get("labels", {})
                    .get("kubernetes.io/service-name")
                    in backends
                    and any(
                        ep.get("conditions", {}).get("ready") is True
                        for ep in obj.get("endpoints", [])
                    )
                    for obj in oracle_items(output, "EndpointSlice")
                ):
                    return True
            return False

        return OraclePlaybook(
            finding="An Ingress references an undefined IngressClass while its backend has Ready endpoints, so the installed controller ignores the route.",
            steps=[
                shell(
                    self.control_node(params),
                    oracle_service_query("ingress,ingressclasses,endpointslices"),
                    "Compare each Ingress class reference with installed classes and backend endpoint readiness.",
                    Check(
                        "The Ingress names no installed class despite available classes and Ready backend endpoints, distinguishing class mismatch from unavailable backends.",
                        undefined_class,
                    ),
                    evidence=True,
                    attempts=6,
                    timeout=30,
                )
            ],
        )

    def inject_fault(self, params: IngressParams) -> None:
        k8s = self.runtime.lab_api
        control = self.control_node(params)
        ingress = self.live_ingress(params)
        self._original = ingress
        classes = {
            obj["metadata"]["name"]
            for obj in k8s.kubectl_json(control, "get ingressclass").get("items", [])
        }
        wrong = "nginx-migrated"
        while wrong in classes:
            wrong += "-old"
        self.undefined_class = wrong

        def edit(spec: dict) -> None:
            spec["ingressClassName"] = wrong

        edit_spec(k8s, control, ingress, edit)
        self.record_k8s_object(
            "ingress",
            ingress["metadata"]["name"],
            namespace=ingress["metadata"]["namespace"],
        )
        logger.info(f"Set ingressClassName {wrong} on Ingress {self.ingress_ref}.")

    def verify_fault(self, params: IngressParams) -> dict:
        def check():
            value = self.live_ingress(params)["spec"].get("ingressClassName")
            classes = self.runtime.lab_api.kubectl_json(
                self.control_node(params), "get ingressclass"
            ).get("items", [])
            missing = value not in {obj["metadata"]["name"] for obj in classes}
            return value == self.undefined_class and missing, {
                "ingress": self.ingress_ref,
                "ingress_class": value,
                "class_undefined": missing,
            }

        return self.poll_verify(check)

    def recover_fault(self, params: IngressParams) -> dict:
        from nika.failures.service_networking.k8s_probes import ingress_class_baseline

        original = getattr(self, "_original", None)
        if not original:
            return {"verified": False, "details": {"error": "No saved Ingress."}}
        restore_spec(self.runtime.lab_api, self.control_node(params), original)
        healthy, details = ingress_class_baseline(self, params)
        restored = self.live_ingress(params)["spec"].get(
            "ingressClassName"
        ) == original["spec"].get("ingressClassName")
        return {
            "verified": restored and healthy,
            "details": {"ingress": self.ingress_ref, **details},
        }
