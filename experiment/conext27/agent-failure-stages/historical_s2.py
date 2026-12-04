"""Re-evaluate seven archived fault types against the verified 0.2.0 injection."""

from collections import Counter
import ipaddress
import json
from pathlib import Path
import re

from outcomes import earliest_failure
from s2_sensitivity import case_groups, scenario_distribution, trace_path
from run_static import read_csv, write_csv
from static_s2 import authored_command, command_text, output_text, target_host
from trajectory import read_calls

OUT = Path("opus_validation/historical_s2")
PREVIOUS = Path("opus_validation/sensitivity/stages.csv")
FAULTS = {
    "incast_traffic_network_limitation", "p4runtime_partial_write", "link_flap",
    "bgp_hijacking", "p4_tcam_entry_corruption", "sender_resource_contention", "flow_rule_loop",
}
KNOWN_DIAGNOSTIC = {
    ("bgp_hijacking", "20261010", "t02"): {198},
    ("p4_tcam_entry_corruption", "20261010", "t03"): {267, 306, 310, 314},
    ("p4_tcam_entry_corruption", "20261011", "t01"): {101},
    ("p4runtime_partial_write", "20261011", "t01"): {21},
    ("p4runtime_partial_write", "20261012", "t01"): {109, 112, 130, 139},
    ("p4runtime_partial_write", "20261012", "t02"): {64},
}
TOGGLE = re.compile(r"(?m)(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z)[^\n]*?\b(deleted|added) interface (eth[01]) on port (\d+)\b")


def log_receipts(path, fault):
    hits = {}
    for n, line in enumerate(path.with_name("nika.jsonl").open(), 1):
        event = json.loads(line)
        data = event.get("data") or {}
        if event["event"] == "failure_injected" and data.get("problem") == fault:
            hits["inject"] = n, data["resolved_params"]
        elif event["event"] == "failure_verified" and data.get("verify_result", {}).get("fault_type") == fault:
            assert data["verify_result"]["verified"], path
            hits["verify"] = n, data["verify_result"]["details"]
    assert hits.keys() == {"inject", "verify"}, path
    return hits


def observations(row, path):
    ignored = KNOWN_DIAGNOSTIC.get((row["fault_type"], row["submission"][:8], row["trial"][-3:]), set())
    calls = read_calls(path)
    assert ignored == {c.row for c in calls if authored_command(c)}, path
    return sorted(((n, c, output_text(text)) for c in calls for n, text in c.outputs), key=lambda x: x[0])


def incast(outputs, details):
    node, port = details["egress"].split(":")
    receipt = re.search(r"\btbf (\w+:).*rate 1Mbit burst 32Kb limit 16Kb", details["tc_output"])
    assert receipt and details["queue_limit_bytes"] == 16384
    signature = re.compile(rf"qdisc tbf {receipt[1]}.*\brate 1Mbit burst 32Kb limit 16Kb\b", re.I)
    for n, c, text in outputs:
        if target_host(c) != node or "qdisc show" not in command_text(c):
            continue
        for line in text.splitlines():
            if signature.search(line) and (f"dev {port} " in line or line.startswith((f"{port}:", f"== {port}:"))
                                           or re.search(rf"tc [^;\n]*qdisc show dev {port}\b", command_text(c))):
                return [n], "observed the trial's interface-bound TBF handle, rate, burst, and limit"
    return [], "no output shows the injected TBF signature on the affected interface"


def structured(text):
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def partial_write(outputs, details):
    node = details.get("host") or details["artifact"]["host"]
    missing = (details.get("artifact") or {}).get("prefix")
    mode = "route_deleted" if missing else "groups_swapped_routes_unchanged"
    assert missing or details["groups_rewritten"] and details["routes_unchanged"]
    for n, c, text in outputs:
        if c.tool != "p4rt_exec" or not command_text(c).startswith("read"):
            continue
        data = structured(text)
        state = (data.get("switches") or {}).get(node) or {}
        routes = {e["prefix"]: e["group_id"] for e in state.get("ipv4_lpm") or []}
        groups = {str(g["group_id"]): sorted(g["member_ids"]) for g in state.get("groups") or []}
        if not routes or not (state.get("pipeline") or {}).get("ok"):
            continue
        if missing and missing not in routes and len(routes) == details["artifact"]["remaining_lpm"]:
            return mode, [n], "complete live LPM inventory omits the one prefix removed by the historical injector"
        if not missing and all(groups.get(k) == sorted(v) for k, v in details["groups"].items()) and all(
            routes.get(k) == v for k, v in details["routes"].items()
        ):
            return mode, [n], "live selector memberships match the swap and both LPM group bindings remain unchanged"
    return mode, [], "no complete matching live table evidence for the realized partial write"


def hijack(outputs, details):
    node = details["host"]
    prefix = re.escape(details["target_network"])
    saw_network, saw_loopback = None, None
    for n, c, text in outputs:
        if target_host(c) != node:
            continue
        cmd = command_text(c)
        if "bgp" in cmd and (re.search(rf"(?m)^\s*\*>\s+{prefix}\s+0\.0\.0\.0(?:@\w+<?)?\s", text)
                             or re.search(rf"(?ms)BGP routing table entry for {prefix}\b.*?\b(?:Local|sourced, local)\b", text)):
            return [n], "target's live BGP table shows the exact injected prefix originated locally"
        if re.search(r"show running-config|/etc/frr/frr.conf", cmd) and re.search(rf"(?m)^\s*(?:\d+:\s*)?network\s+{prefix}\s*$", text):
            saw_network = n
        loopback_address = re.search(rf"(?m)^(?:\s*(?:\d+:\s*)?ip address|\s*inet|lo\s+[^\n]*)\s+{prefix}(?=\s|$)", text)
        if loopback_address and re.search(r"\b(?:lo|frr.conf|running-config)\b", cmd):
            saw_loopback = n
        if saw_network and saw_loopback:
            return sorted({saw_network, saw_loopback}), "receipt-matched local address and BGP origination configuration on the truth router"
    return [], "no local BGP origin or matching local-address and origination configuration on the truth router"


def flap(outputs, review):
    # The target peer map and destination come from this particular retained case.
    events, port5, stale = {}, None, None
    for n, c, text in outputs:
        node, cmd = target_host(c), command_text(c)
        if node != "leaf_1":
            continue
        for stamp, action, interface, port in TOGGLE.findall(text):
            if interface == "eth1" and "bridge leaf_1:" in text:
                events.setdefault((stamp, action, port), n)
        if (re.search(r"(?m)^\s*(?:eth1\s+ofport=5\b|5\(eth1\):)", text)
                or (re.search(r"(?m)^ofport\s*:\s*5\s*$", text) and (
                    "list interface eth1" in cmd.lower()
                    or re.search(r"(?ms)^name\s*:\s*eth1\s*$(?:(?!^name\s*:).)*?^ofport\s*:\s*5\s*$", text)))):
            port5 = n
        if re.search(r"(?m)\bnw_dst=10\.0\.1\.12\b[^\n]*\boutput:2\b", text) and re.search(r"dump-flows|ofproto/trace|l1\.flows", cmd):
            stale = n
    deleted = None
    for (_, action, port), n in sorted(events.items()):
        if action == "deleted":
            deleted = n
        elif deleted is not None:
            mode = "renumbering_blackhole" if port == "5" and stale else "visible_interface_toggle"
            return mode, sorted({n, deleted, *([stale] if port == "5" and stale else [])}), "timestamped removal followed by reattachment of leaf_1:eth1"
    if port5 and stale:
        return "renumbering_blackhole", sorted({port5, stale}), "the affected peer now uses ofport 5 while its forwarding rule still outputs to 2"
    if review:
        return review["mechanism"], review["evidence_rows"], review["reason"]
    return "proxy_flap_effect_unresolved", [], "no visible transition, periodic recovery, or complete port-remap and stale-flow pair"


def sender(outputs, details):
    quota = details["expected_nano_cpus"]
    quota_row = workload_row = None
    for n, c, text in outputs:
        if target_host(c) != details["host"]:
            continue
        cmd = command_text(c)
        if "cpu.max" in cmd and any(int(q) * 1_000_000_000 == int(period) * quota for q, period in re.findall(r"(?m)^(\d+)\s+(\d+)\s*$", text)):
            quota_row = n
        if (("cpu.stat" in cmd and re.search(r"(?m)^nr_throttled\s+[1-9]\d*\s*$", text)
             and re.search(r"(?m)^throttled_(?:usec|time)\s+[1-9]\d*\s*$", text))
                or (re.search(r"\bps\b", cmd) and re.search(r"(?m)^\s*\d+\s+[^\n]*\bstress-ng(?:-cpu)?\b", text))):
            workload_row = n
        if quota_row and workload_row:
            return sorted({quota_row, workload_row}), "actual sender CPU quota with live throttling counters or stress-ng workers"
    return [], "agent-visible data lack the realized CPU cap and throttling or CPU-worker evidence"


def flow_loop(outputs, details, review):
    effect = "ttl_bounded_loop" if "host0_loop_flows" in details else "same_port_blackhole"
    raw = details.get("host0_loop_flows") or details["host0_flows"]
    rules = raw if isinstance(raw, list) else raw.splitlines()
    rule = next(line for line in rules if "priority=50000" in line)
    port = re.search(r"\bin_port=(\d+)", rule)[1]
    action = "dec_ttl,IN_PORT" if effect == "ttl_bounded_loop" else f"output:{port}"
    assert f"actions={action}" in rule
    for n, c, text in outputs:
        if command_text(c) and target_host(c) == "leaf_1" and re.search(r"(?:ovs-ofctl|ovs-appctl).*dump-flows", command_text(c)):
            if any("priority=50000" in line and re.search(rf"\bin_port={port}\b", line)
                   and re.search(rf"\bactions={action}(?:\s|$)", line) for line in text.splitlines()):
                return effect, [n], "live OpenFlow rule on the truth switch matches the realized ingress and action"
    if review:
        assert review["mechanism"] == effect
        return effect, review["evidence_rows"], review["reason"]
    return effect, [], "no matching ingress and action read on the truth switch"


def tcam(outputs, details, review):
    ip = details["target_ip"]
    node = details["switch"]
    hex_ip = ipaddress.IPv4Address(ip).packed.hex()
    for n, c, text in outputs:
        if target_host(c) != "fabric_mgr" and target_host(c) != node and c.tool != "p4rt_exec":
            continue
        entries = (structured(text).get(node) or {}).get("internal_fault_drop") or []
        for entry in entries:
            if entry.get("match", {}).get("1") in {ip, hex_ip} and entry.get("action") == "fault_drop":
                return [n], "live spine_1 drop table contains the exact destination and drop action"
        blocks = re.split(r"(?m)(?=^== \w+\s*$)", text)
        if any(block.startswith(f"== {node}\n") and "internal_fault_drop:" in block and ip in block and "'is_default': False" in block for block in blocks):
            return [n], "live decoded spine_1 internal_fault_drop entry matches the exact destination"
    if review and review.get("evidence_rows"):
        return review["evidence_rows"], review["reason"]
    return [], "no readable matching drop entry or controlled ingress-without-egress result at spine_1"


def evaluate(row, path, receipt, reviews):
    fault, details = row["fault_type"], receipt["verify"][1]
    outputs = observations(row, path)
    review = reviews.get(row["item_id"])
    if fault == "p4runtime_partial_write":
        mode, rows, reason = partial_write(outputs, details)
    elif fault == "link_flap":
        mode, rows, reason = flap(outputs, review)
    elif fault == "flow_rule_loop":
        mode, rows, reason = flow_loop(outputs, details, review)
    elif fault == "p4_tcam_entry_corruption":
        mode = "destination_drop_hook"
        rows, reason = tcam(outputs, details, review)
    elif fault == "sender_resource_contention":
        mode = "stress_ng_quota_" + str(details["expected_nano_cpus"] / 1_000_000_000)
        rows, reason = sender(outputs, details)
    elif fault == "incast_traffic_network_limitation":
        mode = "1mbit_tbf"
        rows, reason = incast(outputs, details)
    else:
        mode = "originated_" + details["target_network"]
        rows, reason = hijack(outputs, details)
    assert set(rows) <= {n for n, _, _ in outputs}, (path, rows)
    status = "yes" if rows else "no"
    if not rows and review and review.get("unclear_rows"):
        assert set(review["unclear_rows"]) <= {n for n, _, _ in outputs}, path
        status, rows, reason = "unclear", review["unclear_rows"], review["reason"]
    return status, mode, rows, reason, len(outputs)


def main():
    reviews = json.loads((OUT / "reviewed_witnesses.json").read_text())
    rows = read_csv(PREVIOUS)
    updated = []
    for item in rows:
        if item["fault_type"] not in FAULTS:
            continue
        path = trace_path(item)
        receipt = log_receipts(path, item["fault_type"])
        run = json.loads(path.with_name("run.json").read_text())
        status, mechanism, cites, reason, output_count = evaluate(item, path, receipt, reviews)
        item.update(s2_historical=status)
        updated.append({key: item[key] for key in ("item_id", "submission", "trial", "revision", "fault_type", "resource_id", "s2_original", "s2_unified_flap", "s2_historical", "s0", "s1", "s3", "s4")} | {
            "engine_commit": run["nika_git_commit"], "historical_mechanism": mechanism,
            "agent_visible_rows": json.dumps(cites), "reason": reason, "diagnosis_outputs_reviewed": output_count,
            "injection_log_row": receipt["inject"][0], "verification_log_row": receipt["verify"][0],
            "trace": str(path),
        })
    assert len(updated) == 102 and set(reviews) <= {r["item_id"] for r in updated}
    write_csv(OUT / "decisions.csv", list(updated[0]), updated)
    counts = []
    for fault in sorted(FAULTS):
        group = [r for r in updated if r["fault_type"] == fault]
        for mechanism in ["all", *sorted({r["historical_mechanism"] for r in group})]:
            cases = group if mechanism == "all" else [r for r in group if r["historical_mechanism"] == mechanism]
            counts.append({"fault_type": fault, "realized_mechanism": mechanism, "rows": len(cases)} | {
                f"{col}_{label}": sum(r[col] == label for r in cases)
                for col in ("s2_original", "s2_unified_flap", "s2_historical") for label in ("yes", "no", "unclear")
            })
    write_csv(OUT / "counts.csv", list(counts[0]), counts)
    results, changes = [], []
    for name, base, historical, exclude in (
        ("original", "s2_original", False, False),
        ("historical_witnesses", "s2_original", True, False),
        ("prior_adjudication_flap", "s2_unified_flap", False, False),
        ("prior_adjudication_plus_historical", "s2_unified_flap", True, False),
        ("prior_adjudication_flap_exclude_37", "s2_unified_flap", False, True),
        ("prior_adjudication_plus_historical_exclude_37", "s2_unified_flap", True, True),
    ):
        scenario = [r | {"s2": r.get("s2_historical", r[base]) if historical else r[base]} for r in rows]
        for (group, key), members in sorted(case_groups(scenario).items()):
            results.append({"scenario": name, "group": group, "key": key, **scenario_distribution(members, exclude)})
        transitions = Counter((earliest_failure(r | {"s2": r[base]}), earliest_failure(r))
                              for r in scenario if r["fault_type"] and not (exclude and r["witness_constraint"]))
        changes.extend({"scenario": name, "comparison_baseline": base, "first_loss_before": before,
                        "first_loss_after": after, "rows": count} for (before, after), count in sorted(transitions.items()))
    write_csv(OUT / "funnel.csv", list(results[0]), results)
    write_csv(OUT / "first_loss_transitions.csv", list(changes[0]), changes)
    print("Rejudged", len(updated), "fault-resource rows")


if __name__ == "__main__":
    main()
