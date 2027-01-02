from nika.net_env.scenario import NetEnvSpec

SCENARIOS = (
    NetEnvSpec(
        catalog_order=80,
        lab_name="routeros_simple_bgp",
        module="nika.net_env.routeros_simple_bgp.lab",
        class_name="RouterOsSimpleBGP",
        licensed_images=True,
        tags=("arp", "link", "bgp", "icmp", "routeros", "pc"),
        supported_backends=("kathara",),
    ),
)
