from nika.net_env.capabilities import (
    CAP_ARP_ACL_HOST,
    CAP_FRR_RIB_FIB,
    CAP_INDEPENDENT_CONTROL_WEB,
    CAP_LINUX_PMTU,
    CAP_NGINX_LOAD_BALANCER,
    CAP_OSPF_MULTI_AREA,
    CAP_PMTU_FRAG_FILTER,
    CAP_TLS_WEB_SERVER,
)
from nika.net_env.scenario import BackendEnvBinding, NetEnvSpec

SCENARIOS = (
    NetEnvSpec(
        catalog_order=20,
        lab_name="campus_lan",
        module="nika.net_env.campus_lan.lab",
        class_name="CampusLan",
        family="campus",
        coverage_major=True,
        capabilities=frozenset(
            {
                CAP_ARP_ACL_HOST,
                CAP_FRR_RIB_FIB,
                CAP_INDEPENDENT_CONTROL_WEB,
                CAP_LINUX_PMTU,
                CAP_NGINX_LOAD_BALANCER,
                CAP_OSPF_MULTI_AREA,
                CAP_PMTU_FRAG_FILTER,
                CAP_TLS_WEB_SERVER,
            }
        ),
        device_profiles={
            profile: BackendEnvBinding(
                module="nika.net_env.campus_lan.lab", class_name="CampusLan"
            )
            for profile in ("iosxr", "routeros")
        },
        tags=(
            "arp",
            "link",
            "web",
            "icmp",
            "frr",
            "dns",
            "ospf",
            "dhcp",
            "pc",
            "mac",
            "http",
            "load_balancer",
            "forwarding_device",
        ),
        supported_backends=("kathara",),
        topo_size=["s", "m", "l"],
    ),
)
