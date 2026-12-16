from nika.net_env.scenario import BackendEnvBinding, NetEnvSpec

# Regional underlay one-way delay on each Site Edge↔provider attachment.
# Branch→HQ crosses two attachments (~40 ms one-way, ~80 ms RTT), under the
# Cisco SD-WAN Small Branch Bulk-Data (300 ms) and Business-Data (400 ms) RTT
# SLA ceilings. See docs/operations/network-scenarios.md.
UNDERLAY_ONE_WAY_DELAY_MS = 20

SCENARIOS = (
    NetEnvSpec(
        catalog_order=30,
        nominal_path_rtt_ms=4 * UNDERLAY_ONE_WAY_DELAY_MS,
        lab_name="enterprise_branch",
        module="nika.net_env.enterprise_branch.lab",
        class_name="EnterpriseBranch",
        coverage_major=True,
        linux_pmtu=True,
        device_profiles={
            profile: BackendEnvBinding(
                module="nika.net_env.enterprise_branch.lab",
                class_name="EnterpriseBranch",
            )
            for profile in ("iosxr", "routeros")
        },
        tags=(
            "arp",
            "link",
            "mac",
            "icmp",
            "frr",
            "bgp",
            "pc",
            "http",
            "vpn",
            "nat",
            "forwarding_device",
        ),
        supported_backends=("kathara",),
        topo_size=["s", "m", "l"],
    ),
)


def is_enterprise_branch_scenario(scenario_name: str) -> bool:
    from nika.net_env.net_env_pool import resolve_scenario_id

    return resolve_scenario_id(scenario_name) == SCENARIOS[0].lab_name
