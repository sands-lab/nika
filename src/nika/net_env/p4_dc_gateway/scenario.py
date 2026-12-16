from nika.net_env.scenario import NetEnvSpec

SCENARIOS = (
    NetEnvSpec(
        catalog_order=60,
        lab_name="p4_dc_gateway",
        module="nika.net_env.p4_dc_gateway.lab",
        class_name="P4DcGateway",
        family="p4",
        coverage_major=True,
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
