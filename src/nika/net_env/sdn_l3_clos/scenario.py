from nika.net_env.scenario import NetEnvSpec

SCENARIOS = (
    NetEnvSpec(
        catalog_order=40,
        lab_name="sdn_l3_clos",
        module="nika.net_env.sdn_l3_clos.l3_clos_topo",
        class_name="SDNL3Clos",
        family="sdn",
        coverage_major=True,
        tags=("link", "sdn", "pc", "mac", "arp", "icmp", "http", "forwarding_device"),
        supported_backends=("kathara",),
        topo_size=["s", "m", "l"],
    ),
)
