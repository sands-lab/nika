from nika.net_env.capabilities import (
    CAP_ARP_ACL_HOST,
    CAP_BGP_AFI_ACTIVATION,
    CAP_BGP_MD5_AUTH,
    CAP_BGP_ORIGIN_HIJACK,
    CAP_BGP_SESSION_POLICY,
    CAP_FRR_RIB_FIB,
    CAP_INDEPENDENT_CONTROL_WEB,
    CAP_LINUX_PMTU,
    CAP_PMTU_FRAG_FILTER,
)
from nika.net_env.scenario import BackendEnvBinding, NetEnvSpec

SCENARIOS = (
    NetEnvSpec(
        catalog_order=10,
        lab_name="dc_clos",
        module="nika.net_env.dc_clos.lab",
        class_name="DCClos",
        coverage_major=True,
        capabilities=frozenset(
            {
                CAP_ARP_ACL_HOST,
                CAP_BGP_AFI_ACTIVATION,
                CAP_BGP_MD5_AUTH,
                CAP_BGP_ORIGIN_HIJACK,
                CAP_BGP_SESSION_POLICY,
                CAP_FRR_RIB_FIB,
                CAP_INDEPENDENT_CONTROL_WEB,
                CAP_LINUX_PMTU,
                CAP_PMTU_FRAG_FILTER,
            }
        ),
        vm_memory="8GiB",
        device_profiles={
            profile: BackendEnvBinding(
                module="nika.net_env.dc_clos.lab", class_name="DCClos"
            )
            for profile in ("iosxr", "routeros")
        },
        tags=(
            "arp",
            "link",
            "mac",
            "bgp",
            "icmp",
            "frr",
            "pc",
            "dns",
            "http",
            "dc_clos",
            "forwarding_device",
        ),
        supported_backends=("kathara", "containerlab"),
        backend_bindings={
            "containerlab": BackendEnvBinding(
                module="nika.net_env.dc_clos.containerlab",
                class_name="ContainerlabDCClos",
            ),
        },
        containerlab_device_profiles=("nokia_srlinux", "sonic"),
        topo_size=["s", "m", "l"],
    ),
)
