"""Join per-fault witness definitions with verified provenance."""

import csv
import json
from pathlib import Path

KB = {
    "bgp_acl_block": "LEAK-SRL-ACL-NAMES",
    "bgp_hijacking": "FNR-BGP-NO-VICTIM",
    "bgp_max_prefix_exceeded": "FNR-BGP-NO-VICTIM",
    "bgp_rpki_invalid_route_leak": "HARNESS-FRR-RPKI-PREFIX-UNKNOWN-CMD; LABEL-RPKI-LEAK-VS-ROA",
    "device_forwarding_packet_corruption": "SIG-PACKET-CORRUPTION-FEW-HOSTS",
    "dns_service_down": "LURE-CAMPUS-BIND9-UNIT-DEAD",
    "host_incorrect_ip": "FNR-DHCP-RENEWAL-HEALS-HOST-IP",
    "host_incorrect_netmask": "FNR-K8S-CLIENT-NETMASK-INERT",
    "icmp_frag_needed_filter_misconfiguration": "FNR-ICMP-FRAG-NO-BOTTLENECK",
    "k8s_coredns_isolated": "FNR-COREDNS-NO-LOOKUP",
    "mtu_mismatch": "FNR-MTU-MISMATCH-SESSIONS-SURVIVE",
    "nat_mapping_removed_without_drain": "FNR-NAT-NO-LIVE-FLOW",
    "p4_tcam_entry_corruption": "FNR-TCAM-ROOT-CAUSE-NOT-INJECTED; LABEL-TCAM-AS-EXACT-MATCH",
    "receiver_resource_contention": "FNR-FIXED-DURATION-INJECTOR-EXPIRES",
    "tcp_receive_window_limited": "FNR-RWND-NO-DOWNLOAD",
    "tcp_syn_flood_attack": "FNR-FIXED-DURATION-INJECTOR-EXPIRES",
}


def main():
    taxonomy = json.loads(Path("witness_sources.json").read_text())
    with Path("witness_rules.tsv").open() as handle:
        rules = {kind: (state, witness, reason)
                 for kind, state, witness, reason in csv.reader(handle, delimiter="\t")}
    assert rules.keys() == taxonomy.keys()
    with Path("witness_feasibility.csv").open("w", newline="") as handle:
        out = csv.writer(handle)
        out.writerow(["fault_type", "family", "witness_definition", "data_source",
                      "deterministic_feasibility", "reason"])
        for kind in sorted(rules, key=lambda k: (taxonomy[k]["family"], k)):
            state, witness, reason = rules[kind]
            meta = taxonomy[kind]
            observed = meta["fields"]
            sources = ["messages.jsonl diagnosis tool results",
                       f"src/nika/{meta['source']} (Oracle and verifier)"]
            for event, label in (
                ("failure_injected", "failure_injected.resolved_params"),
                ("presence/post_inject", "fault_presence_recheck.post_inject.evidence"),
                ("presence/during_agent", "fault_presence_recheck.during_agent.evidence"),
            ):
                if observed.get(event):
                    sources.append(f"nika.jsonl {label}")
            if kind in KB:
                sources.append(f"audit KB {KB[kind]}")
            out.writerow([kind, meta["family"], witness, "; ".join(sources), state, reason])


if __name__ == "__main__":
    main()
