from __future__ import annotations

import copy
from typing import Any, ClassVar

from pydantic import Field

from nika.failures.base import CustomProbes, FailureDomain
from nika.failures.management_orchestration_plane.kubernetes_helpers import (
    _declared_storage_nodes,
    _unserved_port,
    deployment_replicas_zero_oracle_playbook,
    node_taint_oracle_playbook,
    readiness_probe_oracle_playbook,
    worker_partition_oracle_playbook,
)
from nika.failures.rca import UnresolvedRootCauseError, node_resource
from nika.failures.support.benchmark_targets import choice, k8s_control_node
from nika.failures.support.kubernetes.base import (
    LOGS_REQUEST_TIMEOUT_SEC,
    K8sFailure,
    K8sParams,
    control_node_from_net_env,
)
from nika.failures.support.kubernetes.node_filter import DropSpec, NodeFilter
from nika.failures.support.kubernetes.node_filter_base import (
    NodeFilterK8sFailure,
    unfiltered_chains,
)
from nika.failures.support.kubernetes.objects import (
    control_node_root_cause,
    deployment_for_service,
    deployment_object,
    deployment_restored,
    edit_spec,
    local_volume_nodes,
    restore_specs_and_poll,
    selected_service,
    services_for_deployment,
    traffic_backends,
)
from nika.failures.support.oracle import OraclePlaybook
from nika.utils.logger import system_logger

logger = system_logger

APISERVER_PORT = 6443

#: The kubelet is marked NotReady only after the controller manager's
#: node-monitor-grace-period (~40s by default), so verification needs a longer
#: budget than the class default.
NODE_NOTREADY_TIMEOUT_SEC: float = 240.0

TAINT_KEY = "maintenance"
TAINT_VALUE = "true"
TAINT_EFFECT = "NoExecute"


class WorkerApiServerPartitionParams(K8sParams):
    """Parameters for partitioning a worker node from the API server."""

    node_name: str = Field(
        default="",
        description=(
            "Worker device to cut off from the API server. "
            "Defaults to the first non-control-plane cluster node."
        ),
    )
    apiserver_port: int = Field(
        default=APISERVER_PORT,
        description="API server / k3s supervisor port to block (k3s uses 6443).",
    )
    apiserver_address: str = Field(
        default="",
        description=(
            "Single API server address to block. When empty, blocks TCP/6443 to "
            "the control-plane eth0 address and Kubernetes Node InternalIP so the "
            "k3s agent cannot fail over between those paths."
        ),
    )


class WorkerApiServerPartition(NodeFilterK8sFailure):
    failure_domain = FailureDomain.MANAGEMENT_ORCHESTRATION_PLANE
    symptom_probe = "custom"
    symptom_class = "control_plane"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.management_orchestration_plane import k8s_probes as probes

        return CustomProbes(
            baseline=probes.worker_partition_baseline, symptom=probes.worker_partition
        )

    root_cause_name = "k8s_worker_apiserver_partition"
    description = "Worker is partitioned from the Kubernetes API server."
    symptom_desc = (
        "One Kubernetes worker node reports NotReady and stops receiving new pods, "
        "and `kubectl exec` / `kubectl logs` fail for the pods it hosts. Those pods "
        "keep running and answer on their pod IPs, but they are marked not ready and "
        "removed from Service endpoints, so services that depend only on them fail; "
        "after the eviction timeout they stay Terminating. The node itself is still "
        "reachable over the network."
    )
    TAGS: ClassVar[list[str]] = ["kubernetes", "k3s", "k8s_control_plane"]

    Params = WorkerApiServerPartitionParams

    @classmethod
    def benchmark_inject_params(cls, ctx):
        k8s_nodes = ctx.roles.get("k8s_nodes") or []
        control = k8s_control_node(ctx)
        workers = sorted(node for node in k8s_nodes if node != control)
        # Never fall back to the control plane: that inject is rejected at runtime.
        if not workers:
            raise ValueError(
                "k8s_worker_apiserver_partition requires a worker node; "
                f"{ctx.scenario} has only control-plane device {control!r}"
            )
        return {"control_node": control, "node_name": ctx.rng.choice(workers)}

    @classmethod
    def benchmark_node_targets(cls, ctx, targets):
        # Partitioning the control plane from itself is unverifiable.
        control = control_node_from_net_env(ctx.net_env)
        if control:
            targets = [target for target in targets if target != control]
        return targets

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        node_name = inject.get("node_name") or ""
        control = (
            inject.get("control_node") or control_node_from_net_env(ctx.net_env) or ""
        )
        if node_name and control and node_name == control:
            raise ValueError(
                "k8s_worker_apiserver_partition node_name must be a worker device, "
                f"not the control-plane device {control!r}"
            )

    def __init__(self, scenario_name: str | None = None, **kwargs: Any) -> None:
        super().__init__(scenario_name, **kwargs)
        self.blocked_specs: list[str] = []

    def _target_device(self, params: WorkerApiServerPartitionParams) -> str:
        return self._resolve_target_device(params, action_desc="partition a worker")

    def _apiserver_addresses(
        self, params: WorkerApiServerPartitionParams, k8s: Any
    ) -> list[str]:
        if params.apiserver_address:
            return [params.apiserver_address]

        control = self.control_node(params)
        # Agents join via K3S_URL=https://<control>:6443 (lab eth0 /etc/hosts),
        # but after that path is cut they can fail over to the Kubernetes Node
        # InternalIP (often a docker-bridge address on eth1). Block both.
        addresses: list[str] = []
        lab_ip = self.runtime.get_host_ip(control)
        if lab_ip:
            addresses.append(str(lab_ip))

        control_node_name = k8s.k8s_node_for_device(
            control, control, devices=self.cluster_nodes()
        )
        for entry in k8s.k8s_nodes(control):
            if entry.get("name") == control_node_name and entry.get("internal_ip"):
                addresses.append(str(entry["internal_ip"]))
                break

        # Preserve order, drop duplicates.
        unique = list(dict.fromkeys(addresses))
        if not unique:
            raise ValueError(
                f"Cannot resolve the API server address for {control!r}: the node has "
                "no address on its first interface and no InternalIP. Pass "
                "--set apiserver_address=<ip>."
            )
        return unique

    def _drop_specs(
        self, params: WorkerApiServerPartitionParams, k8s: Any
    ) -> list[DropSpec]:
        return [
            DropSpec(address, protocol="tcp", port=params.apiserver_port)
            for address in self._apiserver_addresses(params, k8s)
        ]

    def root_cause_resources(self, params: WorkerApiServerPartitionParams):
        return self._node_root_cause_resources(params)

    def oracle_playbook(self, params: WorkerApiServerPartitionParams) -> OraclePlaybook:
        return worker_partition_oracle_playbook(
            self.control_node(params),
            self._target_device(params),
            params.apiserver_port,
            params.apiserver_address,
        )

    def inject_fault(self, params: WorkerApiServerPartitionParams) -> None:
        k8s = self.runtime.lab_api
        device = self._target_device(params)
        control = self.control_node(params)
        if device == control:
            raise ValueError(
                f"{type(self).__name__} refuses to partition the control-plane device "
                f"{control!r} from itself: that disables kubectl and makes the fault "
                "unverifiable. Name a worker device with --set node_name=<device>."
            )

        specs = self._drop_specs(params, k8s)
        self.blocked_specs = [spec.describe() for spec in specs]
        self.record_k8s_object(
            "Node",
            k8s.k8s_node_for_device(control, device, devices=self.cluster_nodes()),
        )
        self._install_node_filter(device, specs)

        logger.info(
            f"Partitioned {device} from the API server using iptables: "
            f"dropped {', '.join(self.blocked_specs)}. The kubelet can no longer post "
            "status, so the node will report NotReady while its running pods survive."
        )

    def verify_fault(self, params: WorkerApiServerPartitionParams) -> dict:
        k8s = self.runtime.lab_api
        control = self.control_node(params)
        device = self._target_device(params)
        node_name = k8s.k8s_node_for_device(
            control, device, devices=self.cluster_nodes()
        )
        specs = self._drop_specs(params, k8s)
        node_filter = NodeFilter(self.runtime, device)
        apiserver_addresses = [spec.destination for spec in specs]
        apiserver_address = apiserver_addresses[0]

        def evaluate() -> tuple[bool, dict[str, Any]]:
            unfiltered = unfiltered_chains(node_filter, specs)
            rules_installed = not unfiltered

            # The control plane still serves kubectl: only the worker's egress is
            # filtered, which is what makes the fault observable.
            node_entry = next(
                (
                    entry
                    for entry in k8s.k8s_nodes(control)
                    if entry["name"] == node_name
                ),
                None,
            )
            node_ready = bool(node_entry and node_entry.get("ready"))

            pods = k8s.k8s_pods(
                control,
                all_namespaces=True,
                field_selector=f"spec.nodeName={node_name}",
            )
            running = [pod for pod in pods if pod["phase"] == "Running"]

            # kubectl logs is tunnelled through the agent's connection to the
            # supervisor on the blocked port, so it must fail for pods here.
            logs_blocked: bool | None = None
            logs_probe_pod = ""
            if running:
                target_pod = running[0]
                logs_probe_pod = f"{target_pod['namespace']}/{target_pod['name']}"
                result = k8s.kubectl(
                    control,
                    f"logs {target_pod['name']} -n {target_pod['namespace']} --tail=1",
                    timeout=LOGS_REQUEST_TIMEOUT_SEC,
                    check=False,
                )
                logs_blocked = not result.ok

            reachable_paths = {
                address: node_filter.tcp_reachable(address, params.apiserver_port)
                for address in apiserver_addresses
            }
            apiserver_reachable = any(reachable_paths.values())
            # Ping still works: this is a port-scoped partition, not a dead node.
            control_pingable = self.runtime.ping_ok(device, apiserver_address, count=2)

            details: dict[str, Any] = {
                "target_device": device,
                "k8s_node": node_name,
                "apiserver_address": apiserver_address,
                "apiserver_addresses": apiserver_addresses,
                "apiserver_port": params.apiserver_port,
                "blocked_specs": [spec.describe() for spec in specs],
                "unfiltered": unfiltered,
                "node_ready": node_ready,
                "node_condition_source": node_entry or {},
                "pods_on_node": len(pods),
                "pods_running_on_node": len(running),
                "logs_probe_pod": logs_probe_pod,
                "kubectl_logs_blocked": logs_blocked,
                "apiserver_port_reachable": apiserver_reachable,
                "apiserver_port_reachable_by_address": reachable_paths,
                "node_still_pingable": control_pingable,
            }
            return rules_installed and not node_ready, details

        return self._poll_filter_verify(
            evaluate,
            error_details={"target_device": device},
            timeout=NODE_NOTREADY_TIMEOUT_SEC,
        )

    def recheck_artifact(self, params: WorkerApiServerPartitionParams) -> dict:
        """Re-read the worker iptables drops. Does not ping or open kubectl logs."""
        device = self._target_device(params)
        specs = self._drop_specs(params, self.runtime.lab_api)
        unfiltered = unfiltered_chains(NodeFilter(self.runtime, device), specs)
        return self._artifact_recheck_result(
            present=not unfiltered,
            evidence={"target_device": device, "unfiltered": unfiltered},
        )


def _observable_service(
    k8s: Any, control: str, candidates: list[tuple[str, str]]
) -> tuple[str, str]:
    """The first candidate that sits on an Ingress or InferencePool path."""
    backends = {
        (namespace, name) for namespace, name, _url in traffic_backends(k8s, control)
    }
    observable = [pair for pair in candidates if pair in backends]
    if not observable:
        raise ValueError(
            "Deployment has no Service on an Ingress or InferencePool path."
        )
    if len(observable) > 1:
        # The symptom check expects one affected Service and the rest unchanged.
        raise ValueError(f"Deployment backs several observable Services: {observable}.")
    return observable[0]


class DeploymentReplicasZeroParams(K8sParams):
    """Parameters for setting a Deployment's replica count to zero."""

    deployment_name: str = Field(
        default="",
        description=(
            "Deployment to change. When set, that Deployment is resolved first "
            "and must have a Service on an Ingress or InferencePool path. "
            "When omitted, uses the Deployment behind the first such Service."
        ),
    )
    namespace: str = Field(default="", description="Namespace of `deployment_name`.")


def _deployment_targets(
    failure: Any, params: DeploymentReplicasZeroParams
) -> tuple[str, str, str, str]:
    k8s = failure.runtime.lab_api
    control = failure.control_node(params)
    if params.deployment_name:
        deploy = deployment_object(
            k8s, control, params.deployment_name, params.namespace
        )
        namespace = deploy["metadata"]["namespace"]
        name = deploy["metadata"]["name"]
        services = services_for_deployment(k8s, control, deploy)
        if not services:
            raise ValueError(
                f"No Service in {namespace} selects Deployment {name}'s Pods."
            )
        service_ns, service = _observable_service(k8s, control, services)
        return namespace, name, service_ns, service
    namespace, service = selected_service(k8s, control, "", params.namespace)
    deploy = deployment_for_service(k8s, control, namespace, service)
    _observable_service(k8s, control, services_for_deployment(k8s, control, deploy))
    return namespace, deploy["metadata"]["name"], namespace, service


class DeploymentReplicasZero(K8sFailure):
    """A Deployment's ``spec.replicas`` is set to zero.

    An operator or a GitOps rollback can scale a workload to zero, so the
    ReplicaSet deletes every Pod. The Service keeps its selector and has no
    endpoints. Requests for that application fail; other Deployments are
    unchanged. See "Scaling a Deployment" in the Kubernetes documentation:
    https://kubernetes.io/docs/concepts/workloads/controllers/deployment/#scaling-a-deployment
    """

    failure_domain = FailureDomain.MANAGEMENT_ORCHESTRATION_PLANE
    symptom_probe = "custom"
    symptom_class = "unreachable"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.management_orchestration_plane import k8s_probes as probes

        return CustomProbes(
            baseline=probes.replicas_zero_baseline, symptom=probes.replicas_zero_broken
        )

    root_cause_name = "k8s_deployment_replicas_zero"
    description = "A Kubernetes Deployment is scaled to zero replicas."
    TAGS: ClassVar[list[str]] = ["kubernetes", "k3s"]
    Params = DeploymentReplicasZeroParams
    BENCHMARK_TARGETS = "canonical"
    RECORDED_ATTRS = (*K8sFailure.RECORDED_ATTRS, "deployment_ref", "service_ref")

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return {"control_node": k8s_control_node(ctx)}

    def __init__(self, scenario_name: str | None = None, **kwargs: Any) -> None:
        super().__init__(scenario_name, **kwargs)
        self.deployment_ref: str | None = None
        self.service_ref: str | None = None

    def _targets(
        self, params: DeploymentReplicasZeroParams
    ) -> tuple[str, str, str, str]:
        return _deployment_targets(self, params)

    def root_cause_resources(self, params: DeploymentReplicasZeroParams):
        return control_node_root_cause(self, params)

    def oracle_playbook(self, params: DeploymentReplicasZeroParams) -> OraclePlaybook:
        return deployment_replicas_zero_oracle_playbook(
            self.control_node(params), params
        )

    def inject_fault(self, params: DeploymentReplicasZeroParams) -> None:
        k8s = self.runtime.lab_api
        control = self.control_node(params)
        namespace, name, service_ns, service = self._targets(params)
        deploy = deployment_object(k8s, control, name, namespace)
        self._original = deploy
        replicas = int((deploy.get("spec") or {}).get("replicas") or 0)
        if replicas == 0:
            raise ValueError(f"Deployment {namespace}/{name} already has 0 replicas.")

        def edit(spec: dict) -> None:
            spec["replicas"] = 0

        edit_spec(k8s, control, deploy, edit)
        self.deployment_ref = f"{namespace}/{name}"
        self.service_ref = f"{service_ns}/{service}" if service else None
        self.k8s_namespace = namespace
        self.record_k8s_object("deployment", name, namespace=namespace)
        logger.info("Set replicas 0 on Deployment %s.", self.deployment_ref)

    def _replicas(self, params: DeploymentReplicasZeroParams) -> int | None:
        if not self.deployment_ref:
            return None
        namespace, name = self.deployment_ref.split("/", 1)
        value = self.runtime.lab_api.kubectl_jsonpath(
            self.control_node(params),
            f"deploy {name}",
            "{.spec.replicas}",
            namespace=namespace,
        )
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def verify_fault(self, params: DeploymentReplicasZeroParams) -> dict:
        def check():
            replicas = self._replicas(params)
            return replicas == 0, {
                "deployment": self.deployment_ref,
                "replicas": replicas,
            }

        return self.poll_verify(check)

    def recover_fault(self, params: DeploymentReplicasZeroParams) -> dict:
        from nika.failures.support.kubernetes.probes import target_port_baseline

        original = getattr(self, "_original", None)
        k8s = self.runtime.lab_api
        control = self.control_node(params)

        def check():
            assert original is not None
            meta = original["metadata"]
            live = deployment_object(k8s, control, meta["name"], meta["namespace"])
            healthy, details = target_port_baseline(self, params)
            return deployment_restored(live, original) and healthy, {
                "deployment": self.deployment_ref,
                "status": live.get("status"),
                **details,
            }

        return restore_specs_and_poll(
            self,
            params,
            original,
            missing_error="No original Deployment.",
            check_restored=check,
            timeout=900,
        )


class NodeNoExecuteTaintParams(K8sParams):
    """Parameters for adding a NoExecute taint to a Kubernetes node."""

    node_name: str = Field(
        default="",
        description=(
            "Lab device whose Kubernetes Node is tainted. Defaults to a node "
            "that holds a local volume for a business PersistentVolumeClaim."
        ),
    )
    taint_key: str = Field(default=TAINT_KEY, description="Taint key to add.")
    taint_value: str = Field(default=TAINT_VALUE, description="Taint value to add.")


class NodeNoExecuteTaint(K8sFailure):
    """A node carries a NoExecute taint that the workload does not tolerate.

    Pods on that node are evicted. A Pod whose PersistentVolume is pinned to
    the node stays Pending; other nodes remain Ready. See taints and
    tolerations in the Kubernetes documentation:
    https://kubernetes.io/docs/concepts/scheduling-eviction/taint-and-toleration/
    """

    failure_domain = FailureDomain.MANAGEMENT_ORCHESTRATION_PLANE
    symptom_probe = "custom"
    symptom_class = "unreachable"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.management_orchestration_plane import k8s_probes as probes

        return CustomProbes(
            baseline=probes.noexecute_taint_baseline,
            symptom=probes.noexecute_taint_broken,
        )

    root_cause_name = "k8s_node_noexecute_taint"
    description = "A Kubernetes node has a NoExecute taint."
    TAGS: ClassVar[list[str]] = ["kubernetes", "k3s", "k8s_storage"]
    Params = NodeNoExecuteTaintParams
    RECORDED_ATTRS = (*K8sFailure.RECORDED_ATTRS, "k8s_node", "taint")

    @classmethod
    def benchmark_inject_params(cls, ctx):
        control = k8s_control_node(ctx)
        storage = _declared_storage_nodes(ctx.net_env)
        if not storage:
            raise ValueError(
                "k8s_node_noexecute_taint requires a declared storage node."
            )
        return {
            "control_node": control,
            "node_name": choice(ctx.rng, storage, storage[0]),
        }

    @classmethod
    def benchmark_node_targets(cls, ctx, targets):
        storage = set(_declared_storage_nodes(ctx.net_env))
        if storage:
            return [target for target in targets if target in storage]
        return []

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        node_name = inject.get("node_name") or ""
        storage = _declared_storage_nodes(ctx.net_env)
        if storage and node_name and node_name not in storage:
            raise ValueError(
                "k8s_node_noexecute_taint node_name must be a node with a local "
                f"volume; {node_name!r} is not in {storage}"
            )

    def __init__(self, scenario_name: str | None = None, **kwargs: Any) -> None:
        super().__init__(scenario_name, **kwargs)
        self.k8s_node: str | None = None
        self.taint: str | None = None

    def _target_device(self, params: NodeNoExecuteTaintParams) -> str:
        if params.node_name:
            return params.node_name
        live = local_volume_nodes(self.runtime.lab_api, self.control_node(params))
        declared = _declared_storage_nodes(self.net_env)
        nodes = live or declared
        if not nodes:
            raise ValueError(
                "k8s_node_noexecute_taint needs a node whose local volume backs "
                "a business PersistentVolumeClaim."
            )
        return self.runtime.lab_api.k8s_device_for_node(
            self.control_node(params), nodes[0], devices=self.cluster_nodes()
        )

    def _taint_token(self, params: NodeNoExecuteTaintParams) -> str:
        return f"{params.taint_key}={params.taint_value}:{TAINT_EFFECT}"

    def _node_taints(self, params: NodeNoExecuteTaintParams) -> list[dict[str, Any]]:
        k8s = self.runtime.lab_api
        control = self.control_node(params)
        node = self.k8s_node or k8s.k8s_node_for_device(
            control, self._target_device(params), devices=self.cluster_nodes()
        )
        item = k8s.kubectl_json(control, f"get node {node}")
        return list((item.get("spec") or {}).get("taints") or [])

    def _taint_present(self, params: NodeNoExecuteTaintParams) -> bool:
        return any(
            taint.get("key") == params.taint_key
            and taint.get("value") == params.taint_value
            and taint.get("effect") == TAINT_EFFECT
            for taint in self._node_taints(params)
        )

    def root_cause_resources(self, params: NodeNoExecuteTaintParams):
        node = (params.node_name or "").strip()
        if not node:
            raise UnresolvedRootCauseError(
                "k8s_node_noexecute_taint needs node_name for a unique resource."
            )
        return [node_resource(node)]

    def oracle_playbook(self, params: NodeNoExecuteTaintParams) -> OraclePlaybook:
        return node_taint_oracle_playbook(self.control_node(params), params)

    def inject_fault(self, params: NodeNoExecuteTaintParams) -> None:
        k8s = self.runtime.lab_api
        control = self.control_node(params)
        device = self._target_device(params)
        node = k8s.k8s_node_for_device(control, device, devices=self.cluster_nodes())
        self.k8s_node = node
        self.taint = self._taint_token(params)
        volumes = local_volume_nodes(k8s, control)
        if node not in volumes:
            raise ValueError(
                f"{node} has no local volume bound to a business claim; "
                f"tainting it would reschedule the workload. Volumes on {volumes}."
            )
        k8s.kubectl(control, f"taint nodes {node} {self.taint}")
        self.record_k8s_object("Node", node)
        logger.info("Added taint %s on node %s.", self.taint, node)

    def verify_fault(self, params: NodeNoExecuteTaintParams) -> dict:
        def check():
            taints = self._node_taints(params)
            present = any(
                taint.get("key") == params.taint_key
                and taint.get("value") == params.taint_value
                and taint.get("effect") == TAINT_EFFECT
                for taint in taints
            )
            return present, {
                "node": self.k8s_node,
                "taint": self.taint,
                "taints": taints,
            }

        return self.poll_verify(check)

    def recover_fault(self, params: NodeNoExecuteTaintParams) -> dict:
        from nika.failures.support.kubernetes.probes import target_port_baseline

        k8s = self.runtime.lab_api
        control = self.control_node(params)
        node = self.k8s_node
        if node:
            k8s.kubectl(
                control,
                f"taint nodes {node} {params.taint_key}={params.taint_value}:"
                f"{TAINT_EFFECT}-",
                check=False,
            )

        def check():
            healthy, details = target_port_baseline(self, params)
            restored = node is not None and not self._taint_present(params)
            return restored and healthy, {"node": node, "taint": self.taint, **details}

        return self.poll_verify(check, timeout=900)


class ReadinessProbeMisconfigParams(DeploymentReplicasZeroParams):
    """Select the Deployment whose readiness endpoint is misconfigured."""


class ReadinessProbeMisconfig(K8sFailure):
    """A readiness probe addresses a port the application does not serve.

    An application that moves to another port, or a probe copied from another
    service, leaves the probe on a port nothing listens on.

    Kubelet keeps the containers running but marks their Pods not Ready, so
    Service EndpointSlices exclude them from ready backends. See Kubernetes:
    https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/
    https://kubernetes.io/docs/tasks/debug/debug-application/debug-service/
    """

    failure_domain = FailureDomain.MANAGEMENT_ORCHESTRATION_PLANE
    root_cause_name = "k8s_readiness_probe_misconfig"
    description = "A Deployment readiness probe points at an unserved endpoint."
    symptom_probe = "custom"
    symptom_class = "unreachable"

    @staticmethod
    def custom_probes() -> CustomProbes:
        from nika.failures.management_orchestration_plane import k8s_probes as probes

        return CustomProbes(
            baseline=probes.readiness_baseline, symptom=probes.readiness_broken
        )

    TAGS: ClassVar[list[str]] = ["kubernetes", "k3s"]
    required_scenario_capabilities = frozenset({"k8s_cluster"})
    Params = ReadinessProbeMisconfigParams
    BENCHMARK_TARGETS = "canonical"
    RECORDED_ATTRS = (*K8sFailure.RECORDED_ATTRS, "deployment_ref", "service_ref")

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return {"control_node": k8s_control_node(ctx)}

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        if inject.get("namespace") and not inject.get("deployment_name"):
            raise ValueError("namespace requires deployment_name.")

    def __init__(self, scenario_name: str | None = None, **kwargs: Any) -> None:
        super().__init__(scenario_name, **kwargs)
        self.deployment_ref: str | None = None
        self.service_ref: str | None = None
        self.probe_port: int | None = None
        self._original: dict | None = None

    def _targets(self, params):
        return _deployment_targets(self, params)

    def root_cause_resources(self, params):
        return control_node_root_cause(self, params)

    def oracle_playbook(self, params: ReadinessProbeMisconfigParams) -> OraclePlaybook:
        return readiness_probe_oracle_playbook(self.control_node(params), params)

    def inject_fault(self, params):
        k8s = self.runtime.lab_api
        control = self.control_node(params)
        namespace, name, service_ns, service = self._targets(params)
        original = deployment_object(k8s, control, name, namespace)
        if not original["spec"].get("replicas"):
            raise ValueError("Deployment must have running replicas.")
        self._original = original
        self.deployment_ref = f"{namespace}/{name}"
        self.service_ref = f"{service_ns}/{service}"
        self.k8s_namespace = namespace
        self.record_k8s_object("deployment", name, namespace=namespace)
        container = original["spec"]["template"]["spec"]["containers"][0]
        probe = copy.deepcopy(container.get("readinessProbe") or {})
        port = _unserved_port(container)
        self.probe_port = port
        handler = next(
            (h for h in ("httpGet", "tcpSocket", "grpc") if h in probe), None
        )
        if handler:
            probe[handler]["port"] = port
        else:
            probe = {
                "httpGet": {"path": "/healthz", "port": port},
                "periodSeconds": 5,
                "failureThreshold": 1,
            }
        # Drain the previous ReplicaSet so rolling-update availability cannot
        # retain healthy old Pods alongside the unready replacement Pods.
        k8s.kubectl(control, f"scale deploy {name} -n {namespace} --replicas=0")
        selector = original["spec"]["selector"]["matchLabels"]
        labels = ",".join(f"{key}={value}" for key, value in sorted(selector.items()))
        drained = self.poll_verify(
            lambda: (
                not k8s.k8s_pods(control, namespace=namespace, selector=labels),
                {"deployment": self.deployment_ref},
            ),
            timeout=180,
        )
        if not drained["verified"]:
            raise RuntimeError(f"Deployment did not drain: {drained}")

        def edit(spec):
            spec["template"]["spec"]["containers"][0]["readinessProbe"] = copy.deepcopy(
                probe
            )

        edit_spec(k8s, control, original, edit)

    def verify_fault(self, params):
        def check():
            if not self.deployment_ref:
                return False, {"error": "No injected Deployment."}
            namespace, name = self.deployment_ref.split("/", 1)
            live = deployment_object(
                self.runtime.lab_api, self.control_node(params), name, namespace
            )
            probe = (
                live["spec"]["template"]["spec"]["containers"][0].get("readinessProbe")
                or {}
            )
            present = any(
                probe.get(handler, {}).get("port") == self.probe_port
                for handler in ("httpGet", "tcpSocket", "grpc")
            )
            return present and live["spec"].get("replicas", 0) > 0, {
                "deployment": self.deployment_ref,
                "readiness_probe": probe,
            }

        return self.poll_verify(check)

    def recover_fault(self, params):
        original = self._original
        if not original:
            return {"verified": False, "details": {"error": "No original Deployment."}}
        if not self.service_ref:
            return {"verified": False, "details": {"error": "No original Service."}}
        k8s = self.runtime.lab_api
        control = self.control_node(params)
        meta = original["metadata"]
        wanted = original["spec"]["replicas"]
        namespace, service = self.service_ref.split("/", 1)

        def check():
            live = deployment_object(k8s, control, meta["name"], meta["namespace"])
            endpoints = k8s.k8s_service_endpoint_addresses(
                control, service, namespace=namespace
            )
            ok = deployment_restored(live, original) and len(endpoints) >= wanted
            return ok, {
                "deployment": self.deployment_ref,
                "wanted_replicas": wanted,
                "status": live.get("status") or {},
                "ready_endpoints": len(endpoints),
            }

        return restore_specs_and_poll(
            self,
            params,
            original,
            missing_error="No original Deployment.",
            check_restored=check,
            timeout=900,
        )
