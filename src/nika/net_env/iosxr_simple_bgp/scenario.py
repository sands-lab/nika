from nika.net_env.capabilities import CAP_ARP_ACL_HOST, CAP_BGP_ORIGIN_HIJACK
from nika.net_env.scenario import NetEnvSpec

SCENARIOS = (
    NetEnvSpec(
        catalog_order=70,
        lab_name="iosxr_simple_bgp",
        module="nika.net_env.iosxr_simple_bgp.lab",
        class_name="IosXrSimpleBGP",
        heavy_lab=True,
        benchmark_excluded=True,
        licensed_images=True,
        capabilities=frozenset({CAP_ARP_ACL_HOST, CAP_BGP_ORIGIN_HIJACK}),
        vm_memory="8GiB",
        tags=("arp", "link", "bgp", "icmp", "iosxr", "pc"),
        supported_backends=("kathara",),
    ),
)
