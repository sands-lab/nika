from nika.net_env.scenario import NetEnvSpec

SCENARIOS = (
    NetEnvSpec(
        catalog_order=50,
        lab_name="p4_dc_fabric",
        module="nika.net_env.p4_dc_fabric.lab",
        class_name="P4DcFabric",
        family="p4",
        coverage_major=True,
        tags=("link", "pc", "p4", "p4_runtime", "mac", "arp", "icmp", "http"),
        supported_backends=("kathara",),
        topo_size=["s", "m", "l"],
    ),
)
