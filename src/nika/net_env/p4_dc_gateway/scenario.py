from nika.net_env.capabilities import (
    CAP_ARP_ACL_HOST,
    CAP_P4_GATEWAY,
    CAP_P4_INCAST_FABRIC,
    CAP_PMTU_FRAG_FILTER,
)
from nika.net_env.scenario import NetEnvSpec

SCENARIOS = (
    NetEnvSpec(
        catalog_order=60,
        lab_name="p4_dc_gateway",
        module="nika.net_env.p4_dc_gateway.lab",
        class_name="P4DcGateway",
        family="p4",
        coverage_major=True,
        capabilities=frozenset(
            {
                CAP_ARP_ACL_HOST,
                CAP_P4_GATEWAY,
                CAP_P4_INCAST_FABRIC,
                CAP_PMTU_FRAG_FILTER,
            }
        ),
        tags=(
            "link",
            "pc",
            "p4",
            "p4_runtime",
            "mac",
            "arp",
            "icmp",
            "http",
            "int",
            "telemetry",
            "flow_tracking",
            "ecn",
            "queue",
            "l4_load_balancer",
        ),
        supported_backends=("kathara",),
        topo_size=["s", "m", "l"],
    ),
)
