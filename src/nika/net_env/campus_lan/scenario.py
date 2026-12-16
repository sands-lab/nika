from nika.net_env.scenario import BackendEnvBinding, NetEnvSpec

SCENARIOS = (
    NetEnvSpec(
        catalog_order=20,
        lab_name="campus_lan",
        module="nika.net_env.campus_lan.lab",
        class_name="CampusLan",
        family="campus",
        coverage_major=True,
        linux_pmtu=True,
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
