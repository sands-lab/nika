"""Match fault witnesses in agent-visible diagnosis results."""

import re
import json
from ipaddress import ip_network
from pathlib import Path

import yaml

from nika.audit.kb import Policy, Signature
from nika.problems.forwarding_encapsulation_policy.acl import _srl_cpm_drop_179
from nika.problems.support.oracle import contains

from s1 import TARGET_TOOLS, name_token, targets_resource, tokens


AUDIT = Path("nika/src/nika/audit/kb_data")
POLICY = Policy.model_validate(yaml.safe_load((AUDIT / "policy.yaml").read_text()))
NETMASK = Signature.model_validate(yaml.safe_load(
    (AUDIT / "issues/FNR-K8S-CLIENT-NETMASK-INERT.yaml").read_text()
)["detect"][0]).regex
DIAGNOSIS_TOOLS = TARGET_TOOLS | {
    "sdn_onos_rest", "int_query_telemetry", "packet_capture_stop",
    "packet_capture_inspect", "local_shell", "Bash", "Read",
}
FAMILY_PROBES = {
    "addressing_neighbor_naming": r"addr|route|ip\s+a\b|\bip\s+-[\w]+\s+a\b|resolv|\bdig\b|nslookup|getent|arp|neigh|named|dhcp|\bps\b|pgrep|systemctl|\bss\b|ifconfig|qdisc|kubectl|iptables",
    "endpoint_application": r"\bps\b|pgrep|top\b|\bss\b|cpu|gzip|cgroup|proc/|vmstat|mpstat|sar\b",
    "forwarding_encapsulation_policy": r"nft|iptables|ebtables|firewall|\bacl\b|tcpdump|capture|trace|\bwg\b|\bip\b|mtu|\btc\b|\bovs|flow|p4rt|bmv2|p4runtime|switch|kubectl|journalctl|systemctl|\bps\b|pgrep|vtysh|dscp|show\s|\bss\b",
    "link_interface": r"\bip\b|qdisc|\btc\b|ethtool|sys/class/net|ifconfig|iperf|capture|ping|telemetry|\bss\b|link|show\s|traceroute|\bnetstat\b",
    "management_orchestration_plane": r"\bps\b|pgrep|systemctl|journalctl|\bss\b|kubectl|onos|openflow|ovs|iptables|nft|netstat|telnet|\bnc\b|capture",
    "routing_control_plane": r"vtysh|show\s|\binfo\b|bgp|ospf|frr|route|quagga|\bps\b|pgrep|journalctl|systemctl|kubectl|capture|tcpdump|\bip\b",
    "security": r"arp|neigh|\bip\b|dhcp|resolv|vtysh|bgp|show\s|\bss\b|netstat|capture|tcpdump|\bps\b",
    "service_networking": r"p4|learner|pool|nft|iptables|conntrack|\bss\b|kubectl|process|log|systemctl|\bps\b|pgrep|cpu|cgroup|nginx",
    "traffic_queueing_resource": r"\btc\b|qdisc|queue|register|p4|sysctl|/proc/sys|\bss\b|iperf|telemetry|tcpdump|capture",
}
RULE_PROBES = {
    "arp_acl_block": r"\b(?:nft|arptables|ebtables)\b",
    "bgp_acl_block": r"\b(?:nft|iptables|acl|filter)\b",
    "dns_port_blocked": r"\b(?:nft|iptables(?:-save)?)\b",
    "http_acl_block": r"\b(?:nft|iptables(?:-save)?)\b",
    "icmp_acl_block": r"\b(?:nft|iptables(?:-save)?)\b",
    "ospf_acl_block": r"\b(?:nft|iptables(?:-save)?)\b",
    "southbound_port_block": r"\b(?:nft|iptables(?:-save)?)\b",
}
PROBE_OVERRIDES = dict(
    line.split("|", 1) for line in Path(__file__).with_name("witness_probes.txt").read_text().splitlines()
)
ACLS = {
    "arp_acl_block": r"(?:\barp\b|ethertype\s+(?:0x)?0806)",
    "dns_port_blocked": r"(?:\b(?:s|d)port\s+53\b|\b(?:s|d)pt:53\b|--(?:d|s)port\s+53\b)",
    "http_acl_block": r"(?:\bdport\s+80\b|\bdpt:80\b|--dport\s+80\b)",
    "icmp_acl_block": r"\bicmp\b",
    "ospf_acl_block": r"\bospf\b|\b(?:protocol|proto|ipproto|-p)\s+89\b",
    "southbound_port_block": r"\b(?:dport|--dport)\s+6653\b|\bdpt:6653\b",
}
READ_FILTER = re.compile(r"\b(?:nft\s+(?:-\w+\s+)*list|(?:ip|arp|eb)tables(?:-save\b|\s+.*(?:-L\b|-S\b|--list)))")
DROP = contains(r"\b(?:drop|reject)\b")
TRUNCATED = re.compile(r"output of your last command was too long|\[output truncated|\btruncated output\b", re.I)
WITHHELD = re.compile(r"permission denied|command not found|unknown command|invalid choice|operation not permitted", re.I)
READ_P4 = {"read", "read-table", "counters", "gateway-config", "gateway-lb"}


def field(evt, key):
    val = evt.get(key)
    return str(val) if isinstance(val, (int, str)) and not isinstance(val, bool) else ""


def output_text(output):
    """Unwrap agent-visible MCP result envelopes."""
    for _ in range(2):
        try:
            value = json.loads(output)
        except (ValueError, TypeError):
            break
        if not isinstance(value, dict) or "result" not in value:
            break
        output = value["result"] if isinstance(value["result"], str) else json.dumps(value["result"])
    return output


def load_injection(path, fault, case):
    """Read expected values. These rows never receive evidence credit."""
    resolved = dict(case.get("inject") or {})
    expected = {}
    for line in path.open():
        row = json.loads(line)
        data = row.get("data") or {}
        if row["event"] == "failure_injected" and data.get("problem") in (fault, case["problem"]):
            resolved.update(data.get("resolved_params") or {})
        if (row["event"] == "fault_presence_recheck"
                and data.get("phase") == "post_inject"
                and data.get("fault") == fault and data.get("result") == "present"):
            expected.update(data.get("evidence") or {})
    return resolved, expected


def endpoints(resource):
    if resource["kind"] == "link":
        return [tuple(e.rsplit(":", 1)) for e in resource["name"].split("--")]
    if resource["kind"] == "interface":
        return [(resource["node"], resource["name"])]
    return []


def interface_text(text, interface, command):
    """Extract a named interface block, or accept an explicitly scoped read."""
    block = []
    selected = False
    for line in text.splitlines():
        match = re.match(r"^(?:\d+:\s+)?([\w.-]+)(?:@\S+)?(?::\s+|\s+(?=UP\b|DOWN\b|UNKNOWN\b|LOWERLAYERDOWN\b|inet\b|<))", line)
        if match:
            selected = match[1] == interface
        if selected:
            block.append(line)
    if block:
        return "\n".join(block)
    if re.search(r"\b(?:dev|device)\s+" + re.escape(interface) + r"\b", command):
        return text
    return ""


def command_text(call):
    return str(call.args.get("command") or call.args.get("args") or "")


def has_word(text, value):
    return bool(value) and name_token(text, value)


def authored_command(call):
    cmd = command_text(call)
    if call.tool == "p4rt_exec":
        args = tokens(cmd)
        return bool(args and (
            args[0] not in READ_P4 or "--value" in args or any(a.startswith("--value=") for a in args)
        )) and not ({"--help", "-h"} & set(args))
    if call.tool not in POLICY.node_exec_tools:
        return False
    return bool(POLICY.mutating_regex.search(cmd))


def target_host(call):
    for key in ("host_name", "device_name", "device", "host"):
        value = call.args.get(key)
        if isinstance(value, str):
            return value
    return ""


def same_acl_line(text, selector):
    return any(DROP(line) and re.search(selector, line, re.I) for line in text.splitlines())


def acl_witness(fault, call, text, expected):
    cmd = command_text(call)
    if fault == "bgp_acl_block" and "acl" in cmd and _srl_cpm_drop_179(text):
        return True
    if not READ_FILTER.search(cmd):
        return False
    if fault == "bgp_acl_block":
        return same_acl_line(text, r"\b(?:dport|sport|--dport|--sport)\s+179\b|\b(?:dpt|spt):179\b")
    if fault in ACLS:
        recorded_rules = expected.get("rules_present") or {}
        if fault == "dns_port_blocked" and recorded_rules:
            return any(
                re.search(r"\b(?:tcp|udp)\b", line, re.I)
                and re.search(ACLS[fault], line, re.I) and DROP(line)
                for line in text.splitlines()
            )
        return same_acl_line(text, ACLS[fault])
    if fault == "k8s_clusterip_routing_broken":
        cidr = field(expected, "blocked_target")
        return any(DROP(line) and has_word(line, cidr) for line in text.splitlines())
    if fault in {"k8s_coredns_isolated", "k8s_worker_apiserver_partition"}:
        port = 53 if fault == "k8s_coredns_isolated" else 6443
        if port == 53:
            addresses = [expected.get("dns_cluster_ip"), *(expected.get("dns_pod_ips") or [])]
        else:
            addresses = [expected.get("apiserver_address"), *(expected.get("apiserver_addresses") or [])]
        return any(DROP(line) and re.search(rf"(?:dport\s+|dpt:){port}\b", line)
                   and any(has_word(line, ip) for ip in addresses if isinstance(ip, str))
                   for line in text.splitlines())
    return False


def p4_witness(fault, resource, call, text, expected):
    """Compare a live switch record with the archived injected configuration."""
    if call.tool != "p4rt_exec" or not resource.get("node"):
        return False
    argv = tokens(command_text(call))
    if not argv or argv[0] not in {"read", "read-table"} or "--help" in argv:
        return False
    try:
        data = json.loads(text)
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    if fault in {"icmp_frag_needed_filter_misconfiguration",
                 "int_insufficient_mtu_headroom", "p4_ecn_threshold_misconfiguration"}:
        return p4_register_witness(fault, resource, argv, data, expected)
    state = (data.get("switches") or {}).get(resource["node"])
    if not isinstance(state, dict) or state.get("ok") is False or data.get("ok") is False:
        return False
    pipeline = state.get("pipeline") or {}
    if not pipeline.get("ok"):
        return False
    if fault == "p4runtime_pipeline_mismatch":
        planned = expected.get("pipeline") or {}
        names = planned.get("tables") or []
        return (bool(names) and set(names) == set(pipeline.get("tables") or [])
                and pipeline.get("table_count") == planned.get("table_count"))
    routes = state.get("ipv4_lpm")
    groups = {str(group["group_id"]): group.get("member_ids") or []
              for group in state.get("groups") or [] if isinstance(group, dict) and "group_id" in group}
    members = {item["member_id"]: item for item in state.get("members") or []
               if isinstance(item, dict) and "member_id" in item}
    if fault == "p4_action_selector_member_misconfig":
        member = expected.get("member") or {}
        target = expected.get("target") or {}
        number = member.get("member_id")
        port = member.get("port")
        return (number is not None and port is not None
                and members.get(number, {}).get("port") == port
                and number in groups.get(str(target.get("group_id")), []))
    if fault == "p4_ecmp_group_member_missing":
        group = expected.get("group") or {}
        removed = (expected.get("target") or {}).get("member_id")
        actual = groups.get(str(group.get("group_id")), [])
        return bool(removed in members and actual and removed not in actual
                    and sorted(actual) == sorted(group.get("member_ids") or []))
    if not isinstance(routes, list):
        return False
    lpm = {str(entry["prefix"]): entry.get("group_id")
           for entry in routes if isinstance(entry, dict) and "prefix" in entry}
    if fault == "p4_table_entry_misconfig":
        prefix = expected.get("prefix")
        group = expected.get("expected_group_id")
        return bool(prefix in lpm and group is not None and lpm[prefix] == group)
    if fault == "p4_table_entry_missing":
        prefix = expected.get("prefix")
        return bool(lpm and prefix and prefix not in lpm)
    if fault == "p4_table_resource_exhaustion":
        cap = expected.get("capacity")
        return isinstance(cap, int) and cap > 0 and len(lpm) == cap
    if fault == "p4runtime_partial_write" and expected.get("groups_rewritten") is True:
        # The 0.2.0 verifier records the swapped groups and the unchanged routes.
        wanted_groups, wanted_routes = expected.get("groups") or {}, expected.get("routes") or {}
        return (bool(wanted_groups and wanted_routes)
                and all(groups.get(g) == ids for g, ids in wanted_groups.items())
                and all(lpm.get(p) == group for p, group in wanted_routes.items()))
    return False


REGISTER_NAMES = {
    "icmp_frag_needed_filter_misconfiguration": "icmp_acl",
    "int_insufficient_mtu_headroom": "int_mtu_config",
    "p4_ecn_threshold_misconfiguration": "ecn_config",
}


def p4_register_witness(fault, resource, argv, data, expected):
    node = resource["node"]
    if data.get("ok") is False:
        return False
    table = REGISTER_NAMES[fault]
    if argv[0] == "read-table":
        if "--switch" not in argv or argv.index("--switch") + 1 >= len(argv):
            return False
        if argv[argv.index("--switch") + 1] != node:
            return False
        rows = (data.get("tables") or {}).get(table)
    else:
        state = (data.get("switches") or {}).get(node) or {}
        rows = (state.get("runtime_config") or {}).get(table)
    if not isinstance(rows, list):
        return False
    for row in rows:
        if not isinstance(row, dict) or row.get("is_default"):
            continue
        match = row.get("match") or {}
        if table == "icmp_acl":
            if (match == {"type": 3, "code": 4} or row.get("keys") == [3, 4]) and row.get("action") == "drop":
                return True
        else:
            # Use the port binding from the resolved injection record.
            port = expected.get("bmv2_port")
            value_key = "mtu" if table == "int_mtu_config" else "threshold"
            expected_key = "int_mtu" if table == "int_mtu_config" else "threshold"
            live_port = match.get("egress_spec")
            value = (row.get("params") or {}).get(value_key)
            if port is not None and value is not None and str(live_port) == str(port) and value == expected.get(expected_key):
                return True
    return False


SERVICE_NAMES = {
    "bmv2_switch_down": ("simple_switch", r"simple_switch(?:_grpc)?"),
    "dhcp_service_down": ("dhcpd", r"dhcpd|isc-dhcp-server"),
    "dns_service_down": ("named", r"named"),
    "frr_service_down": ("frr", r"frr"),
    "sdn_controller_crash": ("onos", r"onos"),
}


def native_state_witness(fault, call, text, params, expected):
    cmd = command_text(call)
    if fault in SERVICE_NAMES:
        process, service = SERVICE_NAMES[fault]
        if re.search(rf"\b(?:systemctl\s+(?:status|is-active)|service)\s+['\"]?(?:{service})(?:\.service)?\b", cmd):
            if re.search(rf"(?is)(?<![\w.-])(?:{service})\.service[^\n]*\n.{{0,400}}?\bActive:\s+(?:inactive|failed)\b", text):
                return True
            if len(tokens(cmd)) == 3 and re.search(r"\bsystemctl\s+is-active\b", cmd):
                return text.strip() in {"inactive", "failed"}
        if re.fullmatch(r"ps\s+(?:aux(?:ww)?|-e[fF]|-[a-z]*e[a-z]*)", cmd.strip()):
            # A complete ps inventory has a header and includes PID 1.
            lines = text.splitlines()
            if not lines or "PID" not in lines[0].split():
                return False
            index = lines[0].split().index("PID")
            pids = {line.split()[index] for line in lines[1:] if len(line.split()) > index}
            if "1" not in pids:
                return False
            process = {
                "bmv2_switch_down": r"simple_switch(?:_grpc)?",
                "frr_service_down": r"zebra|bgpd|ospfd|ospf6d|isisd|staticd|watchfrr",
                "sdn_controller_crash": r"onos|org\.apache\.karaf",
            }.get(fault, process)
            return not re.search(rf"(?mi)(?<![\w.-])(?:{process})(?![\w.-])", text)
        return False
    if fault in {"receiver_resource_contention", "sender_resource_contention"}:
        if not re.match(r"^ps\s+aux", cmd):
            return False
        rows = [line.split(maxsplit=10) for line in text.splitlines()]
        return sum(len(row) == 11 and row[2].replace(".", "", 1).isdigit() and float(row[2]) >= 50
                   and re.search(r"(?:^|/)gzip(?:\s|$)", row[-1]) is not None for row in rows) >= 2
    if fault == "bgp_max_prefix_exceeded":
        peer = field(expected, "neighbor_ip")
        if not peer or target_host(call) != expected.get("receiver") or "bgp" not in cmd:
            return False
        blocks = re.split(r"(?m)(?=^BGP neighbor )", text)
        return any(has_word(block.splitlines()[0], peer) and re.search(
            r"exceeded the max\. no\. of prefixes|maximum.prefix exceeded", block, re.I)
            for block in blocks if block.startswith("BGP neighbor "))
    if fault == "lb_pending_connection_update_race":
        lag = field(params, "learning_delay_ms")
        expected_live = (expected.get("learner") or {}).get("learning_delay_ms")
        if expected_live is None or expected.get("healthy_learning_delay_ms") == expected_live:
            return False
        return bool(lag and re.search(r"learner|lb.agent|gateway-lb", cmd, re.I)
                    and re.search(rf'"?learning_delay_ms"?\s*[:=]\s*{re.escape(lag)}\b', text))
    if fault == "dhcp_missing_subnet":
        subnet = field(expected, "subnet")
        # Require a full virtual configuration read with a parseable subnet block.
        if subnet and re.fullmatch(r"cat\s+\S*dhcpd\.conf", cmd.strip()):
            subnets = re.findall(r"(?m)^\s*subnet\s+(\d+(?:\.\d+){3})\s+netmask\s+\d+(?:\.\d+){3}\s*\{", text)
            return bool(subnets) and subnet not in subnets and text.count("{") == text.count("}")
    if fault == "ospf_neighbor_missing":
        dropped = expected.get("dropped_network")
        if isinstance(dropped, list) and dropped and re.search(r"vtysh.*show running-config", cmd):
            ospf = re.search(r"(?ms)^router ospf\s*\n(.*?)(?:^exit\b|^!)", text)
            if ospf:
                networks = re.findall(r"(?m)^\s*network\s+(\S+)\s+area\s+\S+", ospf[1])
                return bool(networks) and dropped[0] not in networks
    if fault == "vrf_dscp_remarking" and READ_FILTER.search(cmd):
        interface = field(params, "intf_name")
        return any(interface and has_word(line, interface)
                   and re.search(r"\bdscp\s+(?:ef|46)\s+.*\bdscp\s+set\s+(?:cs0|0)\b", line, re.I)
                   for line in text.splitlines())
    return False


def wireguard_peer_view(text, command, interface):
    chunks = re.split(r"(?m)(?=^interface:\s+)", text)
    for chunk in chunks:
        header = chunk.partition("\n")[0]
        if re.fullmatch(rf"interface:\s+{re.escape(interface)}\s*", header):
            return chunk
    if re.search(rf"\bwg\s+show\s+{re.escape(interface)}(?:\s|$)", command):
        return text
    return ""


def wireguard_witness(fault, call, text, expected, interface):
    cmd = command_text(call)
    if not re.search(r"\bwg\s+show\b", cmd):
        return False
    scoped = wireguard_peer_view(text, cmd, interface)
    if fault == "wireguard_peer_key_misconfiguration":
        wrong_key = field(expected, "expected_public_key")
        return bool(wrong_key and re.search(
            rf"(?m)^\s*peer:\s+{re.escape(wrong_key)}\s*$", scoped))
    wanted = field(expected, "target_prefix")
    hub = field(expected, "hub_tunnel_ip")
    allowed = re.findall(r"(?m)^\s*allowed ips:\s+([^\n]+)$", scoped)
    if len(allowed) != 1 or not wanted or not hub:
        return False
    try:
        networks = [ip_network(s.strip()) for s in allowed[0].split(",")]
        target = ip_network(wanted)
        hub_host = ip_network(f"{hub}/32")
        return (any(hub_host.subnet_of(n) for n in networks if n.version == hub_host.version)
                and not any(target.overlaps(n) for n in networks if n.version == target.version))
    except ValueError:
        return False


def full_interface_inventory(command, text):
    return bool(re.fullmatch(r"ip\s+(?:(?:-\w+)\s+)*(?:link|addr|address|a|l)(?:\s+show)?", command.strip())
                and re.search(r"(?m)^(?:\d+:\s+)?lo(?:[:\s])", text))




def direct_witness(fault, resource, call, text, params, expected, task):
    """Match scoped native state and compare to expected injected values."""
    cmd = command_text(call)
    host = target_host(call)
    nodes = {expected.get("host")} | set(expected.get("target_devices") or [])
    nodes.update(str(expected.get(key, "")) for key in ("target_device", "dhcp_server"))
    bound = targets_resource(call, resource)
    if fault in RULE_PROBES or fault in {
        "k8s_clusterip_routing_broken", "k8s_coredns_isolated", "k8s_worker_apiserver_partition",
    }:
        return (bound or (bool(host) and host in nodes)) and acl_witness(fault, call, text, expected)
    for node, interface in endpoints(resource):
        if host != node:
            continue
        scoped = interface_text(text, interface, cmd)
        if fault.startswith("wireguard_") and wireguard_witness(fault, call, text, expected, interface):
            return True
        if fault == "host_missing_ip" and full_interface_inventory(cmd, text):
            if re.search(r"\b(?:addr|address|a)\b", cmd) and scoped and re.search(r"\bUP\b", scoped):
                return not bool(re.search(r"\binet\s+\d", scoped))
        if fault == "link_detach" and not scoped and full_interface_inventory(cmd, text):
            return True
        if fault == "link_down" and re.search(r"\bip\b.*\b(?:link|addr|l|a)\b", cmd):
            if re.search(r"\b(?:NO-CARRIER|LOWERLAYERDOWN)\b|\bstate DOWN\b|^\S+\s+DOWN\s", scoped, re.M):
                return True
        if fault == "link_detach" and re.search(r"\bip\b.*\b(?:link|addr|l|a)\b", cmd):
            if any(has_word(line, interface) and re.search(
                r"(?:cannot find device|does not exist|no such device)", line, re.I)
                   for line in text.splitlines()):
                return True
        if fault in {"host_incorrect_ip", "host_incorrect_netmask", "host_ip_conflict",
                     "mac_address_conflict", "mtu_mismatch"} and re.search(
                         r"\b(?:ip|ifconfig|ethtool)\b", cmd):
            if fault == "host_incorrect_ip":
                return has_word(scoped, field(expected, "injected_ip"))
            if fault == "host_incorrect_netmask":
                if task.endswith("h5b4decc91a36") and NETMASK.search(scoped):
                    return True
                prefix = field(expected, "expected_prefix") or field(params, "netmask_prefix")
                return bool(prefix and re.search(rf"\b(?:\d+\.){{3}}\d+/{re.escape(prefix)}\b", scoped))
            if fault == "host_ip_conflict":
                address = field(expected, "ip_b")
                return bool(address and re.search(rf"\binet\s+{re.escape(address)}(?:/|\s)", scoped))
            if fault == "mac_address_conflict":
                mac = field(expected, "mac_0")
                return bool(mac and re.search(r"\blink/ether\s+" + re.escape(mac), scoped, re.I))
            mtu = (field(expected, "observed_mtu") if node == expected.get("host")
                   else field(expected, "peer_mtu") if expected.get("peer") == f"{node}:{interface}" else "")
            return bool(mtu and scoped and re.search(rf"\bmtu\s+{re.escape(mtu)}\b", scoped, re.I))
    if (fault.startswith("p4") or fault in REGISTER_NAMES) and p4_witness(
        fault, resource, call, text, expected | {"bmv2_port": params.get("bmv2_port")}
    ):
        return True
    if fault == "dns_record_error":
        if not (bound or re.search(r"\b(?:dig|nslookup|host)\b", cmd)):
            return False
        domain = field(expected, "target_website").rstrip(".")
        address = field(expected, "wrong_ip")
        if not domain or not address:
            return False
        if any(re.search(rf"(?<![\w.-]){re.escape(domain)}\.?\s", line, re.I)
               and has_word(line, address) and re.search(r"\bA\b", line)
               for line in text.splitlines()):
            return True
        return (has_word(cmd, domain) and bool(re.search(r"\bdig\b.*\+short", cmd))
                and text.strip() == address)
    if not bound and not (fault == "k8s_networkpolicy_deny" and host == expected.get("control_node") and "kubectl" in cmd):
        return False
    if fault == "arp_cache_poisoning" and re.search(r"\b(?:arp|neigh)\b", cmd):
        return any(has_word(line, field(expected, "gateway")) and
                   has_word(line, field(expected, "fake_mac")) for line in text.splitlines())
    if fault == "bgp_asn_misconfig" and re.search(r"bgp|frr", cmd, re.I):
        asn = field(expected, "wrong_asn")
        return bool(asn and re.search(rf"\b(?:local AS number|router bgp|autonomous-system)\s+{re.escape(asn)}\b", text, re.I))
    if fault == "host_incorrect_dns":
        address = field(expected, "fake_dns_ip")
        return bool(address and re.search(rf"(?m)^\s*nameserver\s+{re.escape(address)}(?:\s|$)", text))
    if fault == "host_incorrect_gateway":
        gateway = field(expected, "expected_gateway")
        return bool(gateway and re.search(rf"(?m)^\s*default\s+via\s+{re.escape(gateway)}(?:\s|$)", text))
    if fault == "host_static_blackhole":
        network = field(expected, "network")
        return bool(network and re.search(rf"(?m)^\s*blackhole\s+{re.escape(network)}(?:\s|$)", text))
    if fault == "dns_lookup_latency" and re.search(r"\btc\b.*\bqdisc\s+show", cmd):
        intf = field(params, "intf_name")
        ms = field(params, "delay_ms")
        if not intf or not ms:
            return False
        return any(
            (" dev " + intf + " " in f" {line} " or has_word(cmd, intf))
            and re.search(r"\bnetem\b", line)
            and re.search(rf"\bdelay\s+(?:{re.escape(ms)}(?:\.0+)?ms|{int(ms)/1000:g}(?:\.0+)?s)\b", line)
            for line in text.splitlines()
        )
    if fault.startswith("dhcp_spoofed_"):
        option, value = {
            "dhcp_spoofed_dns": ("domain-name-servers", field(expected, "wrong_dns")),
            "dhcp_spoofed_gateway": ("routers", field(expected, "grep_result").partition("routers ")[2].partition(";")[0].strip()),
            "dhcp_spoofed_subnet": ("subnet-mask", field(expected, "subnet_mask_option")),
        }[fault]
        return bool(value and re.search(rf"\boption\s+{option}\s+{re.escape(value)}(?:\s|;|$)", text))
    if fault == "ospf_area_misconfiguration" and "ospf" in cmd:
        new = set(map(str, expected.get("running_areas") or [])) - set(map(str, expected.get("orig_areas") or []))
        return any(re.search(rf"\barea\s+(?:0\.0\.0\.)?{re.escape(area)}\b", text, re.I) for area in new)
    if fault == "tcp_receive_window_limited":
        cap = field(expected, "target_buffer_bytes")
        return bool(cap and re.search(rf"(?m)tcp_rmem\s*=\s*\d+\s+\d+\s+{re.escape(cap)}\b", text)
                    and re.search(r"(?m)tcp_moderate_rcvbuf\s*=\s*0\b", text))
    if fault == "k8s_networkpolicy_deny":
        return any(policy_witness(obj, resource, expected) for obj in kubectl_objects(text))
    return native_state_witness(fault, call, text, params, expected)


def kubectl_objects(text):
    try:
        obj = yaml.safe_load(text)
    except yaml.YAMLError:
        return []
    if not isinstance(obj, dict):
        return []
    items = obj.get("items", [obj])
    return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []


def policy_witness(obj, resource, expected):
    meta, spec = obj.get("metadata") or {}, obj.get("spec") or {}
    if not isinstance(meta, dict) or not isinstance(spec, dict):
        return False
    selector = expected.get("pod_selector")
    pod_selector = spec.get("podSelector")
    if not isinstance(pod_selector, dict):
        return False
    labels = pod_selector.get("matchLabels") or {}
    return (obj.get("kind") == "NetworkPolicy"
            and meta.get("name") == resource["name"]
            and meta.get("namespace") == resource["namespace"]
            and isinstance(selector, str) and "=" in selector
            and labels == dict([selector.split("=", 1)])
            and "Ingress" in (spec.get("policyTypes") or [])
            and not spec.get("ingress"))


def same_probe(call, tool, args):
    if call.tool != tool:
        return False
    for key, value in args.items():
        if key == "timeout":
            continue
        actual = call.args.get(key)
        if key == "command" and isinstance(value, str) and isinstance(actual, str):
            # Absence predicates require the original command and its bounds.
            if tokens(actual) != tokens(value):
                return False
        elif actual != value:
            return False
    return True


def oracle_witness(plans, fault, resource, samples, single_resource):
    """Replay Oracle Check predicates over matching archived probes."""
    for plan in plans:
        if not any(c["fault_type"] == fault for c in plan.root_causes) and plan.fault_type != fault:
            continue
        saved = {}
        hits = []
        checks = 0
        for step in plan.playbook.steps:
            if not step.evidence and not step.save_as:
                continue
            if step.evidence:
                checks += 1
            try:
                args = step.args(saved) if callable(step.args) else step.args
            except (KeyError, ValueError):
                continue
            for call, row, text in samples:
                if not same_probe(call, step.tool, args):
                    continue
                try:
                    passed = step.expect is None or step.expect(text)
                except (ValueError, KeyError, TypeError, AttributeError):
                    passed = False
                if not passed:
                    continue
                if step.evidence:
                    hits.append((call, row))
                if step.save_as:
                    saved[step.save_as] = text
                break
        if checks and len(hits) == checks and (
            single_resource or any(targets_resource(call, resource) for call, _ in hits)
        ):
            return sorted({row for _, row in hits})
    return []


def candidate_calls(calls, fault, family):
    probe = re.compile(PROBE_OVERRIDES.get(fault, FAMILY_PROBES[family]), re.I)
    return [
        call for call in calls
        if (call.tool in DIAGNOSIS_TOOLS or call.tool.startswith("k8s_"))
        and (
            probe.search(call.tool)
            or probe.search(command_text(call))
            or (call.tool in {"local_shell", "Read", "Bash"}
                and probe.search(json.dumps(call.args)))
            or any(probe.search(output_text(text)) for _, text in call.outputs)
        )
    ]


def classify(calls, fault, resource, case, task, feasibility, family, plans, params, expected):
    if feasibility != "yes":
        return "unresolved", [], "fault_type_" + feasibility
    candidates = candidate_calls(calls, fault, family)
    first_mutation = next((call.row for call in calls if authored_command(call)), float("inf"))
    samples = []
    for call in candidates:
        if call.row >= first_mutation:
            break
        for row, raw in call.outputs:
            text = output_text(raw)
            if text.strip() and not (POLICY.truncated_regex.search(text) or TRUNCATED.search(text)
                                     or POLICY.tool_error_regex.search(text) or WITHHELD.search(text)):
                if re.match(r"^\s*(?:echo|printf)\b", command_text(call)) and not call.tool == "p4rt_exec":
                    continue
                samples.append((call, row, text))
    hits = [row for call, row, text in samples
            if direct_witness(fault, resource, call, text, params, expected, task)]
    if hits:
        return "yes", sorted(set(hits)), "native_witness"
    hits = oracle_witness(plans, fault, resource, samples, len(case["root_causes"]) == 1)
    if hits:
        return "yes", hits, "oracle_predicates"
    if not candidates:
        return "no", [], "no_relevant_tool_probe"
    return "unresolved", [], "no_conclusive_witness_in_relevant_probes"
