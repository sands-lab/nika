from nika.net_env.scenario import BackendEnvBinding, NetEnvSpec

SCENARIOS = (
    NetEnvSpec(
        catalog_order=10,
        lab_name="dc_clos",
        module="nika.net_env.dc_clos.lab",
        class_name="DCClos",
        coverage_major=True,
        linux_pmtu=True,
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
