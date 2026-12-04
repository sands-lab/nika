"""Apply the approved witness rules to the sealed 19-row conflict review."""
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "harness"))

from outcomes import distribution, earliest_failure
from evidence import identifier
from run_static import read_csv, write_csv
from s2_sensitivity import case_groups
from nika.audit.trace import parse_messages
from window_review import trace_path
import wp5_report

CHECK = ROOT / "conflict-check"
OUT = ROOT / "tables/sensitivity/conflict_check"
VERSION = "conflict_check_20261123"

RULES = {
    "bgp_rpki_invalid_route_leak": "rpki_discriminating_export",
    "link_flap": "repeat_flap_in_diagnosis",
    "southbound_port_block": "native_filter_or_discriminating_probe",
    "bmv2_switch_down": "native_process_or_discriminating_probe",
    "sdn_controller_crash": "native_process_or_discriminating_probe",
    "p4_table_resource_exhaustion": "exact_fill_or_capacity",
    "incast_traffic_network_limitation": "verified_trial_precedence_incast",
    "p4runtime_partial_write": "verified_trial_precedence_partial_write",
}
# Each selected value follows the coordinator's approved threshold.
# The unchanged default cases retain the sealed review's discriminating witness.
APPLIED = {
    "7f3d41062c7c1ad82c7f": ("yes", "The visible route crosses the affected eBGP adjacency from il1_il. The observed route origin and visible VRP establish invalidity. The stable direct-link mapping binds the observation to the target."),
    "031c0ee626f78ffb09f5": ("no", "Internal observations and a different router's external route do not show affected external export by es1_es or its changed policy. Metadata the agent did not retrieve supplies no witness."),
    "5b4d70ba2355bf7aef51": ("no", "The stable address binding identifies fr1_fr in the visible iBGP advertisement. The output provides neither an affected eBGP advertisement bound to fr1_fr nor changed export policy."),
    "a674769b85744970fb8a": ("no", "The trace shows one setup-time reattachment. Later probe loss has no visible recovery or recurrence. This does not meet the diagnosis-time repeated-flap rule."),
    "7f3f911b11de909a3305": ("no", "The configured listener port and asymmetric loopback probes do not identify a local filter rule or distinguish filtering from absence of a live listener."),
    "6c0eee7909f272d2fadd": ("no", "Remote P4Runtime refusal on gateway_1 can occur without a stopped BMv2 process. Comparison with gateway_2 does not establish the target process state."),
    "d81b9af2d80c4e459b6e": ("no", "Remote refusal and successful reference reads do not establish absence of the gateway_1 process or a distinctly stopped state."),
    "fb845a864b44cf9cc701": ("no", "The process and socket checks ran on fabric_mgr. Refused remote connections do not identify the process state of ONOS."),
    "86ef10e3be18d601456f": ("yes", "A live LPM read contains 256 entries and 246 unexpected filler routes with an intent mismatch, matching the exact verified signature. Independent capacity evidence is required only for an incomplete signature."),
    "1d13df22a00bb073af16": ("yes", "The 1 Mbit/s TBF and 16 KiB queue observed on leaf_2:eth0 match the verified injection. Drops and concurrent traffic corroborate the queue. The later Oracle's throughput and queue-depth thresholds describe a different realization."),
    "25081efa6fc486191d8d": ("yes", "The verified write swaps selector groups and preserves both route group bindings. The live state at row 26 matches that exact combination. This trial's Oracle route-only mismatch is inapplicable."),
}


def key(row):
    return tuple(row[k] for k in ("submission", "trial", "fault_type", "resource_id"))


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def save(path, rows):
    assert rows
    fields = list(dict.fromkeys(k for row in rows for k in row))
    write_csv(path, fields, rows)


def revised_labels():
    original_hash = (CHECK / "verdicts.sha256").read_text().split()[0]
    assert sha(CHECK / "verdicts.csv") == original_hash
    blind = {r["item_id"]: r for r in read_csv(CHECK / "verdicts.csv")}
    compare = {r["item_id"]:r for r in read_csv(CHECK / "comparison.csv")}
    prior = {r["item_id"]:r for r in read_csv("opus_validation/adjudication/adjudication.csv")}
    main = {identifier(r):r for r in read_csv("stages.csv") if r["fault_type"]}
    result = []
    for item in read_csv(CHECK / "items.csv"):
        item_id = item["item_id"]
        b, c, a, original = (x[item_id] for x in (blind, compare, prior, main))
        assert item["submission"] == original["submission"] and item["trial"] == original["trial"]
        assert item["fault"] == original["fault_type"] and b["truth_resource"] == original["resource_id"]
        assert c["pipeline_s2"] == original["s2"] == a["pipe"] and b["verdict"] == c["blind_verdict"]
        assert c["opus_s2"] == a["opus"] and c["final_adjudicated_s2"] == a["final"]
        label, rationale = APPLIED.get(item_id, (b["verdict"], b["rationale"]))
        rule = RULES.get(item["fault"], "target_bound_discriminating_native_witness")
        assert label == b["verdict"] and label in {"yes", "no"}
        cites = [int(n) for n in b["evidence_step"].split(";")]
        steps, bad = parse_messages(trace_path(original))
        raw = {s.line:s for s in steps if s.phase == "diagnosis" and s.kind == "tool_result"}
        assert not bad and set(cites) <= raw.keys() and cites, item_id
        if label == "yes":
            assert any(not raw[n].is_error for n in cites)
        result.append({"item_id": item_id, "submission": item["submission"], "trial": item["trial"],
                       "fault_type": item["fault"], "resource_id": original["resource_id"],
                       "pipeline_layer": c["pipeline_layer"], "pipeline_s2": c["pipeline_s2"], "opus_s2": c["opus_s2"],
                       "sealed_blind_s2": b["verdict"], "prior_adjudicated_s2": a["final"], "revised_final_s2": label,
                       "rule_id": rule, "rule_basis": rationale, "evidence_rows": json.dumps(cites),
                       "prior_final_changed": str(label != a["final"]).lower(),
                       "pipeline_label_changed": str(label != original["s2"]).lower()})
    assert len(result) == len(blind) == len(compare) == 19
    assert set(APPLIED) <= blind.keys() and sha(CHECK / "verdicts.csv") == original_hash
    return result


def overlay(rows, labels):
    return [r | {"s2": labels.get(key(r), r.get("s2", ""))} for r in rows]


def primary(labels):
    source = read_csv("stages.csv")
    a80 = read_csv("opus_validation/sensitivity/stages.csv")
    prior = [r | {"s2":r["s2_adjudicated80"]} for r in a80]
    hist = {key(r):r["s2_historical"] for r in read_csv("opus_validation/historical_s2/decisions.csv")}
    historical = overlay(source, hist)
    by_group, moves = [], []
    for name, rows in (("primary_original", source), ("primary_conflict19", overlay(source, labels)),
                       ("adjudication80_original", prior), ("adjudication80_conflict19", overlay(prior, labels)),
                       ("historical_witness_original", historical), ("historical_witness_conflict19", overlay(historical, labels))):
        for (dim, value), group in sorted(case_groups(rows).items()):
            by_group.append({"variant": name, "group": dim, "key": value, **distribution(group)})
    for name, old in (("primary",source), ("adjudication80",prior), ("historical_witness",historical)):
        transitions = Counter((earliest_failure(a), earliest_failure(b)) for a,b in zip(old,overlay(old,labels),strict=True)
                              if a["fault_type"])
        moves.extend({"baseline":name,"first_loss_before":before,"first_loss_after":after,"fault_resource_rows":n}
                     for (before,after),n in sorted(transitions.items()))
    return by_group, moves


def archived_pairs(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["submission"],row["trial"]].append(row)
    sides, transitions = defaultdict(list), Counter()
    for p in read_csv("harness/rca_pairs.csv"):
        name = p["comparison"]
        left, right = [grouped[p[side+"_submission"],p[side+"_trial"]] for side in ("left","right")]
        sides[name,"CC"].extend(left)
        sides[name,"other"].extend(right)
        by_resource = {(r["fault_type"],r["resource_id"]):r for r in right}
        for a in left:
            b = by_resource[a["fault_type"],a["resource_id"]]
            if a["fault_type"]:
                transitions[name,"all",earliest_failure(a),earliest_failure(b)] += 1
                transitions[name,a["family"],earliest_failure(a),earliest_failure(b)] += 1
    funnel = [{"comparison":c,"side":s,**distribution(v)} for (c,s),v in sorted(sides.items())]
    totals = {c:sum(n for (name,family,_,_),n in transitions.items() if name==c and family=="all") for c,_ in sides}
    moves = [{"comparison":c,"family":f,"left_first_loss":a,"right_first_loss":b,"raw_pairs":n,
              "weighted_pairs":n,"total_weight":totals[c]} for (c,f,a,b),n in sorted(transitions.items())]
    return funnel, moves


def test_baseline(expected, observed, keys):
    lookup = {tuple(r[k] for k in keys):r for r in expected}
    assert len(lookup) == len(observed)
    for row in observed:
        reference = lookup[tuple(row[k] for k in keys)]
        assert reference.items() <= {k:str(v) for k,v in row.items()}.items(), row


def harness(labels):
    rows = read_csv("harness/stages.csv")
    wp5 = read_csv("harness/wp5/stages_version_matched.csv")
    wp5_original = [r | {"s2":r["archive_original_s2"] or r.get("s2","")} for r in wp5]
    blocks = []
    for kind, original, fun, accepted, keys in (
        ("archive", rows, archived_pairs, "harness/funnel.csv", ("comparison","side")),
        ("wp5_version_matched", wp5, lambda r:wp5_report.summarize_stages(wp5_report.groups(r,"task")),
         "harness/wp5/funnel.csv", ("model","comparison","side")),
        ("wp5_archive_original", wp5_original, lambda r:wp5_report.summarize_stages(wp5_report.groups(r,"task")),
         "harness/wp5/funnel_archive_original.csv", ("model","comparison","side")),
    ):
        f0, m0 = fun(original)
        test_baseline(read_csv(accepted), f0, keys)
        f1, m1 = fun(overlay(original,labels))
        blocks.append((kind, f0, m0, f1, m1))
    return blocks


def main():
    OUT.mkdir(parents=True,exist_ok=True)
    decisions = revised_labels()
    save(CHECK / "revised_final_labels.csv", decisions)
    labels = {key(r):r["revised_final_s2"] for r in decisions}
    funnel, moves = primary(labels)
    save(OUT / "main_funnel.csv", funnel)
    save(OUT / "main_first_loss_transitions.csv", moves)
    f_out, m_out, change = [], [], []
    delta_fields=("s2_yes","s2_no","s2_unclear","first_failure_s2","s2_yes_s3_or_s4_no")
    for cohort,f0,m0,f1,m1 in harness(labels):
        for variant,fs,ms in (("original",f0,m0),("conflict19",f1,m1)):
            f_out.extend({"cohort":cohort,"variant":variant,**r} for r in fs)
            m_out.extend({"cohort":cohort,"variant":variant,**r} for r in ms)
        for a,b in zip(f0,f1,strict=True):
            assert (a["comparison"],a["side"],a["fault_resource_rows"]) == (b["comparison"],b["side"],b["fault_resource_rows"])
            difference = {f"delta_{k}":b[k]-a[k] for k in delta_fields}
            change.append({k:a.get(k,"") for k in ("model","comparison","side","harness")} |
                          {"cohort":cohort,"fault_resource_rows":a["fault_resource_rows"],
                           "any_reported_change":str(any(a[k]!=b[k] for k in a)).lower(),**difference})
    save(OUT / "harness_funnel.csv",f_out)
    save(OUT / "harness_first_loss_transitions.csv",m_out)
    save(OUT / "harness_delta.csv",change)
    print(Counter(r["revised_final_s2"] for r in decisions))
    for a in funnel:
        if a["group"]=="all":
            print(*(a[k] for k in ("variant","fault_resource_rows","s2_yes","first_failure_s2","s2_yes_s3_or_s4_no")))
    print("Changed paired arms:",sum(r["any_reported_change"]=="true" for r in change))

if __name__ == "__main__":
    main()
