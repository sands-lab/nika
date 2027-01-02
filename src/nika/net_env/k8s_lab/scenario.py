from nika.net_env.capabilities import (
    CAP_BGP_ORIGIN_HIJACK,
    CAP_INGRESS_NGINX,
    CAP_K8S_CLUSTER,
    CAP_K8S_IMAGE_CACHE,
    CAP_LINUX_PMTU,
    CAP_PMTU_FRAG_FILTER,
)
from nika.net_env.scenario import NetEnvSpec

SCENARIOS = (
    NetEnvSpec(
        catalog_order=140,
        lab_name="k8s_lab",
        module="nika.net_env.k8s_lab.lab",
        class_name="K8sFatTreeBGP",
        family="kubernetes",
        heavy_lab=True,
        coverage_major=True,
        fixed_cluster=True,
        capabilities=frozenset(
            {
                CAP_BGP_ORIGIN_HIJACK,
                CAP_INGRESS_NGINX,
                CAP_K8S_CLUSTER,
                CAP_K8S_IMAGE_CACHE,
                CAP_LINUX_PMTU,
                CAP_PMTU_FRAG_FILTER,
            }
        ),
        vm_memory="8GiB",
        tags=(
            "kubernetes",
            "k3s",
            "k8s_control_plane",
            "k8s_workload",
            "ingress",
            "metallb",
            "coredns",
            "kube_proxy",
            "k8s_storage",
            "network_policy",
            "fat-tree",
            "bgp",
            "frr",
            "link",
            "pc",
            "icmp",
            "arp",
            "mac",
        ),
        supported_backends=("kathara",),
        topo_size=["s", "m", "l"],
        deploy_defaults={"topo_size": "m"},
    ),
)
