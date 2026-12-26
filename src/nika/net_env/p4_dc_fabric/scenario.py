from nika.net_env.capabilities import (
    CAP_ARP_ACL_HOST,
    CAP_INDEPENDENT_CONTROL_WEB,
    CAP_P4_FABRIC,
    CAP_P4_INCAST_FABRIC,
)
from nika.net_env.scenario import NetEnvSpec

SCENARIOS = (
    NetEnvSpec(
        catalog_order=50,
        lab_name="p4_dc_fabric",
        module="nika.net_env.p4_dc_fabric.lab",
        class_name="P4DcFabric",
        family="p4",
        coverage_major=True,
        capabilities=frozenset(
            {
                CAP_ARP_ACL_HOST,
                CAP_INDEPENDENT_CONTROL_WEB,
                CAP_P4_FABRIC,
                CAP_P4_INCAST_FABRIC,
            }
        ),
        tags=("link", "pc", "p4", "p4_runtime", "mac", "arp", "icmp", "http"),
        supported_backends=("kathara",),
        topo_size=["s", "m", "l"],
    ),
)
