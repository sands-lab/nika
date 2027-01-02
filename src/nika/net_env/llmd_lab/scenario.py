from nika.net_env.capabilities import CAP_K8S_CLUSTER, CAP_K8S_IMAGE_CACHE
from nika.net_env.scenario import NetEnvSpec

SCENARIOS = (
    NetEnvSpec(
        catalog_order=150,
        lab_name="llmd_lab",
        module="nika.net_env.llmd_lab.lab",
        class_name="LLMDInferenceCluster",
        family="llm_serving",
        heavy_lab=True,
        coverage_major=True,
        fixed_cluster=True,
        capabilities=frozenset({CAP_K8S_CLUSTER, CAP_K8S_IMAGE_CACHE}),
        vm_memory="8GiB",
        tags=(
            "kubernetes",
            "k3s",
            "k8s_control_plane",
            "metallb",
            "coredns",
            "kube_proxy",
            "network_policy",
            "llm",
            "inference",
            "link",
            "pc",
            "http",
            "icmp",
            "arp",
            "mac",
        ),
        supported_backends=("kathara",),
        topo_size=["s", "m", "l"],
        deploy_defaults={"topo_size": "m"},
    ),
)
