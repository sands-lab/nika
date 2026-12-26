from nika.net_env.capabilities import (
    CAP_ARP_ACL_HOST,
    CAP_BGP_AFI_ACTIVATION,
    CAP_BGP_MD5_AUTH,
    CAP_BGP_ORIGIN_HIJACK,
    CAP_BGP_PREFIX_LIST,
    CAP_BGP_SESSION_POLICY,
    CAP_BRANCH_OVERLAY,
    CAP_HIGH_BDP_WAN_HTTP,
    CAP_LINUX_PMTU,
    CAP_PMTU_FRAG_FILTER,
)
from nika.net_env.scenario import BackendEnvBinding, NetEnvSpec

# Regional underlay one-way delay on each Site Edge↔provider attachment.
# Branch→HQ crosses two attachments (~40 ms one-way, ~80 ms RTT), under the
# Cisco SD-WAN Small Branch Bulk-Data (300 ms) and Business-Data (400 ms) RTT
# SLA ceilings. See docs/operations/scenarios/campus-enterprise.md.
UNDERLAY_ONE_WAY_DELAY_MS = 20

SCENARIOS = (
    NetEnvSpec(
        catalog_order=30,
        nominal_path_rtt_ms=4 * UNDERLAY_ONE_WAY_DELAY_MS,
        lab_name="enterprise_branch",
        module="nika.net_env.enterprise_branch.lab",
        class_name="EnterpriseBranch",
        coverage_major=True,
        capabilities=frozenset(
            {
                CAP_ARP_ACL_HOST,
                CAP_BGP_AFI_ACTIVATION,
                CAP_BGP_MD5_AUTH,
                CAP_BGP_ORIGIN_HIJACK,
                CAP_BGP_PREFIX_LIST,
                CAP_BGP_SESSION_POLICY,
                CAP_BRANCH_OVERLAY,
                CAP_HIGH_BDP_WAN_HTTP,
                CAP_LINUX_PMTU,
                CAP_PMTU_FRAG_FILTER,
            }
        ),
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
