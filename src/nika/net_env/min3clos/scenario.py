from nika.net_env.scenario import NetEnvSpec

SCENARIOS = (
    NetEnvSpec(
        catalog_order=130,
        lab_name="min3clos",
        module="nika.net_env.min3clos.lab",
        class_name="ContainerlabMin3Clos",
        family="srl_clos",
        coverage_major=True,
        vm_memory="8GiB",
        tags=(
            "clos",
            "srl",
            "bgp",
            "link",
            "containerlab",
            "fabric",
            "forwarding_device",
            "arp",
        ),
        supported_backends=("containerlab",),
        containerlab_device_profiles=("nokia_srlinux", "sonic"),
        topo_size=5,
    ),
)
