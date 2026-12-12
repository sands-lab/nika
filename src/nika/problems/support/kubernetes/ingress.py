"""Resolve Ingress faults against the same namespaced object offline and live."""

from pydantic import Field

from nika.problems.rca import k8s_resource
from nika.problems.support.benchmark_targets import k8s_control_node
from nika.problems.support.kubernetes.base import K8sParams, K8sProblemBase


class IngressParams(K8sParams):
    ingress_ref: str | None = Field(
        default=None,
        description="Ingress namespace/name. Defaults to the first declared target in lexical order.",
    )


class IngressProblemBase(K8sProblemBase):
    Params = IngressParams
    RECORDED_ATTRS = (*K8sProblemBase.RECORDED_ATTRS, "ingress_ref")

    @classmethod
    def targets(cls, net_env):
        return sorted(net_env.kubernetes_ingresses)

    @classmethod
    def target_ref(cls, net_env, ref):
        targets = cls.targets(net_env)
        if not targets:
            raise ValueError("No eligible Ingress in this environment.")
        if ref is None:
            return targets[0]
        if ref not in targets:
            raise ValueError(f"Unknown or ineligible Ingress {ref!r}.")
        return ref

    @classmethod
    def benchmark_inject_params(cls, ctx):
        return {
            "control_node": k8s_control_node(ctx),
            "ingress_ref": cls.target_ref(ctx.net_env, None),
        }

    @classmethod
    def benchmark_inject_options(cls, ctx, base):
        return [{**base, "ingress_ref": ref} for ref in cls.targets(ctx.net_env)]

    @classmethod
    def validate_benchmark_inject(cls, ctx, inject):
        control = inject.get("control_node")
        if control and control not in ctx.devices:
            raise ValueError(f"Unknown Kubernetes control node {control!r}.")
        cls.target_ref(ctx.net_env, inject.get("ingress_ref"))

    def ingress_resource(self, params: IngressParams):
        ref = self.target_ref(self.net_env, params.ingress_ref)
        namespace, name = ref.split("/", 1)
        return k8s_resource("Ingress", name, namespace=namespace)

    def live_ingress(self, params):
        self.ingress_ref = self.target_ref(self.net_env, params.ingress_ref)
        namespace, name = self.ingress_ref.split("/", 1)
        return self.runtime.lab_api.kubectl_json(
            self.control_node(params), f"get ingress {name} -n {namespace}"
        )
