"""Read native forwarding state by declared device capabilities."""

from __future__ import annotations


def export_script(capabilities) -> tuple[str, str]:
    caps = set(capabilities)
    if "routeros" in caps:
        from nika.service.lab.routeros_api import CLI_COMMAND

        return "routeros", "\n" + "\n".join(
            f"echo '@@@ {label}'\n" + CLI_COMMAND.format(command=command)
            for label, command in [
                ("routeros_routes", "/ip route print terse without-paging"),
                ("routeros_bgp", "/routing bgp session print detail without-paging"),
                ("routeros_addresses", "/ip address print detail without-paging"),
                ("routeros_arp", "/ip arp print detail without-paging"),
            ]
        ) + "\n"
    if "iosxr" in caps:
        from nika.service.lab.iosxr_api import CLI_COMMAND

        return "iosxr", "\n" + "\n".join(
            f"echo '@@@ {label}'\n" + CLI_COMMAND.format(command=command)
            for label, command in [
                ("iosxr_fib", "show cef ipv4 detail"),
                ("iosxr_rib", "show route ipv4 unicast detail"),
                ("iosxr_bgp", "show bgp summary"),
                ("iosxr_interfaces", "show ipv4 interface brief"),
            ]
        ) + "\n"
    if "nokia_srlinux" in caps or "srlinux" in caps:
        return "srlinux", ""
    if "sonic" in caps:
        return "sonic", (
            "\nsec rule4 ip -j -4 rule show\n"
            "sec link_details ip -j -d link show\n"
            "sec kernel_release uname -r\n"
            "sec boot_id cat /proc/sys/kernel/random/boot_id\n"
            "sec ecmp_hash_policy cat /proc/sys/net/ipv4/fib_multipath_hash_policy\n"
            "sec ecmp_hash_seed cat /proc/sys/net/ipv4/fib_multipath_hash_seed\n"
            "sec ecmp_hash_fields cat /proc/sys/net/ipv4/fib_multipath_hash_fields\n"
            "sec ip_snmp cat /proc/net/snmp\n"
            "sec ip_forward cat /proc/sys/net/ipv4/ip_forward\n"
            "echo '@@@ sonic_rib'\nvtysh -c 'show ip route json'\n"
        )
    if "ovs" in caps:
        return (
            "openflow",
            '\nfor bridge in $(ovs-vsctl list-br); do\necho "@@@ ovs_flows:$bridge"\novs-ofctl -O OpenFlow13 dump-flows "$bridge"\novs-ofctl -O OpenFlow13 dump-groups "$bridge"\ndone\n',
        )
    if "p4runtime" in caps:
        if "bmv2" not in caps:
            from nika.service.kathara.bmv2_api import p4rt_command

            return "p4runtime", "\necho '@@@ p4runtime'\n" + p4rt_command("read") + "\n"
        return "p4runtime", ""
    return "linux", (
        "\necho '@@@ kernel_release'\nuname -r\n"
        "echo '@@@ boot_id'\ncat /proc/sys/kernel/random/boot_id\n"
        "echo '@@@ ecmp_hash_policy'\ncat /proc/sys/net/ipv4/fib_multipath_hash_policy\n"
        "echo '@@@ ecmp_hash_seed'\ncat /proc/sys/net/ipv4/fib_multipath_hash_seed\n"
        "echo '@@@ ecmp_hash_fields'\ncat /proc/sys/net/ipv4/fib_multipath_hash_fields\n"
        "sec rule4 ip -j -4 rule show\n"
        "sec link_details ip -j -d link show\n"
        "if have iptables-save; then\n"
        "sec nat4 iptables-save -c -t nat\n"
        "sec filter4 iptables-save -c -t filter\n"
        "sec mangle4 iptables-save -c -t mangle\n"
        "fi\n"
        "if have nft; then sec nft_rules nft -j list ruleset; fi\n"
        "sec ip_snmp cat /proc/net/snmp\n"
        "sec ip_forward cat /proc/sys/net/ipv4/ip_forward\n"
        "if have bridge; then\n"
        "sec bridge_vlans bridge -j vlan show\n"
        "sec bridge_fdb bridge -j fdb show\n"
        "fi\n"
        "if have kubectl; then\n"
        "sec k8s_nodes kubectl get nodes -o json --request-timeout=5s\n"
        "sec k8s_services kubectl get services -A -o json --request-timeout=5s\n"
        "sec k8s_endpoint_slices kubectl get endpointslices -A -o json --request-timeout=5s\n"
        "fi\n"
    )
