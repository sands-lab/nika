"""Recompute the archived WP1 funnel under supplemental S2 decisions."""

from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
import re

import run_model  # Make the NIKA audit trace adapter available.
from evidence import identifier
from nika.audit.trace import parse_messages
from outcomes import distribution, earliest_failure
from run_static import read_csv, write_csv
from static_s2 import authored_command, output_text, target_host
from trajectory import read_calls
from window_review import trace_path

ADJ = Path("opus_validation/adjudication")
OUT = Path("opus_validation/sensitivity")
LOG_EVENT = re.compile(r"(?m)(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z)[^\n]*?\b(deleted|(?:re-)?added) interface ([\w.-]+)\b")


def visible_toggle(row):
    resources = defaultdict(set)
    for end in row["resource_id"].removeprefix("link/").split("--"):
        host, interface = end.rsplit(":", 1)
        resources[host].add(interface)
    events = defaultdict(dict)
    for call in read_calls(trace_path(row)):
        if authored_command(call):
            break
        host = target_host(call)
        if host not in resources:
            continue
        for line, raw in call.outputs:
            for stamp, event, interface in LOG_EVENT.findall(output_text(raw)):
                if interface in resources[host]:
                    key = (datetime.fromisoformat(stamp), event)
                    events[host, interface].setdefault(key, line)
    for named, evidence in events.items():
        deleted = None
        for (_, event), line in sorted(evidence.items()):
            if event == "deleted":
                deleted = line
            elif deleted is not None:
                return named, sorted({line, deleted})
    return None, []


def witness_constraint(row, corruption_id):
    if row["task"] == "enterprise_branch__bgp_hijac__h93dd2b8e7404" and row["fault_type"] == "bgp_hijacking":
        return "bgp_hijacking_no_legitimate_origin"
    if row["fault_type"] == "silent_egress_packet_loss":
        return "silent_egress_fault_table_and_int_visibility"
    if row["fault_type"] == "sender_resource_contention":
        return "sender_resource_contention_cpu_probe_visibility"
    if row["fault_type"] == "link_packet_corruption" and identifier(row) == corruption_id:
        return "first_adjudicated_link_corruption_no_netem"
    return ""


def packet_audit(adjudicated, by_id):
    rows = []
    for a in adjudicated:
        source = by_id[a["item_id"]]
        packet = json.loads((Path("opus_validation/blind_packets") / (a["item_id"] + ".json")).read_text())
        seen = {o["row"]: o for c in packet["tool_window"] for o in c["outputs"]}
        steps, bad = parse_messages(trace_path(source))
        assert not bad
        calls = {s.call_id: s.line for s in steps if s.phase == "diagnosis" and s.kind == "tool_call"}
        raw = {s.line: s for s in steps if s.phase == "diagnosis" and s.kind == "tool_result"}
        cites = json.loads(a["evidence_rows"])
        missing = sorted(n for n in cites if n not in seen and n in raw and not raw[n].is_error)
        missing_calls = sorted({calls[raw[n].call_id] for n in missing if raw[n].call_id in calls})
        flagged = packet["potentially_relevant_calls_outside_window"]
        model_packet = Path(source["model_receipt"]).with_name("packet.json") if source["model_receipt"] else None
        shared_missing = shared_unflagged = ""
        if model_packet:
            model_view = json.loads(model_packet.read_text())
            if "tool_window" in model_view:
                model_seen = {o["row"] for c in model_view["tool_window"] for o in c["outputs"]}
                absent_in_both = set(missing) - model_seen
                model_flagged = set(model_view.get("potentially_relevant_calls_outside_window", []))
                unflagged_in_both = {calls[raw[n].call_id] for n in absent_in_both if raw[n].call_id in calls}
                shared_missing = json.dumps(sorted(absent_in_both))
                shared_unflagged = json.dumps(sorted(unflagged_in_both - model_flagged - set(flagged)))
        rows.append({"n": a["n"], "item_id": a["item_id"], "fault": a["fault"], "pipe": a["pipe"], "final": a["final"],
                     "raw_checked": a["checked_raw_trace"], "cited_rows": json.dumps(cites),
                     "missing_success_output_rows": json.dumps(missing), "missing_success_call_rows": json.dumps(missing_calls),
                     "missing_unflagged_call_rows": json.dumps(sorted(set(missing_calls) - set(flagged))),
                     "packet_flagged_call_rows": json.dumps(flagged),
                     "missing_error_rows": json.dumps(sorted(n for n in cites if n not in seen and n in raw and raw[n].is_error)),
                     "excerpted_cited_output_rows": json.dumps(sorted(n for n in cites if n in seen and seen[n].get("excerpted_for_packet"))),
                     "non_output_citation_rows": json.dumps(sorted(n for n in cites if n not in raw)),
                     "gpt_packet": str(model_packet) if model_packet else "", "shared_missing_success_output_rows": shared_missing,
                     "shared_unflagged_missing_call_rows": shared_unflagged, "trace": str(trace_path(source))})
    return rows


def case_groups(rows):
    groups = defaultdict(list)
    for r in rows:
        for group in (("all", "all"), ("agent", r["submission"]), ("family", r["family"]),
                      ("fault_type", r["fault_type"] or "healthy"),
                      ("agent_family", f'{r["submission"]}/{r["family"]}')):
            groups[group].append(r)
    return groups


def scenario_distribution(rows, excluded):
    complete = distribution(rows)
    if not excluded:
        return complete
    filtered = distribution([r for r in rows if not r["witness_constraint"]])
    # S0 is trial-level. A removed truth resource does not change its trial's anomaly label.
    for key in complete:
        if key == "trials" or key.startswith(("s0_", "healthy_", "fault_detection_", "fault_no_verdict_")):
            filtered[key] = complete[key]
    return filtered


def main():
    OUT.mkdir(exist_ok=True)
    stages = read_csv("stages.csv")
    by_id = {identifier(r): r for r in stages if r["fault_type"]}
    adjudicated = read_csv(ADJ / "adjudication.csv")
    assert len(adjudicated) == len({r["item_id"] for r in adjudicated}) == 80
    assert Counter(r["final"] for r in adjudicated) == {"yes": 55, "no": 25}
    assert Counter(r["agrees_with"] for r in adjudicated) == {"opus": 53, "pipeline": 20, "neither": 7}
    assert sum(r["checked_raw_trace"] == "True" for r in adjudicated) == 68
    for a in adjudicated:
        r = by_id[a["item_id"]]
        assert (r["submission"], r["trial"], r["fault_type"], r["s2"]) == (a["submission"], a["trial"], a["fault"], a["pipe"])
    labels = {r["item_id"]: r for r in adjudicated}
    corruption = next(a["item_id"] for a in adjudicated if a["fault"] == "link_packet_corruption")
    scoped, toggles = [], []
    for source in stages:
        item = identifier(source)
        a = labels.get(item)
        row = source | {"item_id": item, "s2_original": source.get("s2", ""),
                        "s2_adjudicated80": a["final"] if a else source.get("s2", ""),
                        "adjudication_n": a["n"] if a else "", "adjudication_rows": a["evidence_rows"] if a else "",
                        "witness_constraint": witness_constraint(source, corruption)}
        named, lines = visible_toggle(row) if row["fault_type"] == "link_flap" else (None, [])
        row["s2_unified_flap"] = "yes" if named else row["s2_adjudicated80"]
        row["visible_toggle_rows"] = json.dumps(lines)
        if named:
            toggles.append({"item_id": item, "submission": row["submission"], "trial": row["trial"],
                            "endpoint": ":".join(named), "output_rows": json.dumps(lines),
                            "original_s2": row["s2_original"], "adjudicated_s2": row["s2_adjudicated80"],
                            "trace": str(trace_path(row))})
        scoped.append(row)
    results, transitions = [], []
    for name, field, excluded in (("original", "s2_original", False),
                                  ("adjudication_80", "s2_adjudicated80", False),
                                  ("adjudication_80_flap", "s2_unified_flap", False),
                                  ("original_exclude_constrained", "s2_original", True),
                                  ("adjudication_80_flap_exclude_constrained", "s2_unified_flap", True)):
        rows = [r | {"s2": r[field]} for r in scoped]
        for (group, key), members in sorted(case_groups(rows).items()):
            constraints = sum(bool(r["witness_constraint"]) for r in members)
            results.append({"scenario": name, "group": group, "key": key, "marked_constraint_rows": constraints,
                            "excluded_constraint_rows": constraints if excluded else 0,
                            **scenario_distribution(members, excluded)})
        delta = Counter((earliest_failure(r | {"s2": r["s2_original"]}),
                         "excluded" if excluded and r["witness_constraint"] else earliest_failure(r))
                        for r in rows if r["fault_type"])
        transitions.extend({"scenario": name, "original_first_loss": a, "sensitivity_first_loss": b, "rows": n}
                           for (a, b), n in sorted(delta.items()))
    audit = packet_audit(adjudicated, by_id)
    for name, rows in (("stages.csv", scoped), ("funnel.csv", results), ("first_loss_transitions.csv", transitions),
                       ("visible_link_flaps.csv", toggles), ("packet_omissions.csv", audit),
                       ("constrained_rows.csv", [r for r in scoped if r["witness_constraint"]])):
        fields = list(dict.fromkeys(k for r in rows for k in r))
        write_csv(OUT / name, fields, rows)
    for r in results:
        if r["group"] == "all":
            print(r["scenario"], r["fault_resource_rows"], r["first_failure_s2"], r["first_failure_unresolved"],
                  r["s2_yes"], r["s2_yes_s3_or_s4_no"], r["excluded_constraint_rows"])
    print("Toggle cases", len(toggles), "packet audit", len(audit))


if __name__ == "__main__":
    main()
