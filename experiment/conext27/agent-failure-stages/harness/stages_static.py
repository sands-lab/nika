"""Extend S0–S4 to the matched harness traces with the approved S2 rules."""

from collections import Counter, defaultdict
import json
from pathlib import Path

import pairs
from nika.agents.oracle.plan import row_plans
from nika.problems.rca import RootCause
from nika.workflows.benchmark.trials import case_key_for_row

from outcomes import adjudications, distribution, earliest_failure, scored_trial
from run_static import read_csv, write_csv
from s1 import hit_rows
from static_s2 import classify, load_injection
from trajectory import read_calls


def trial_stages(path, submission, revision, case, score, definitions, original=None):
    task = case_key_for_row(case)
    truth = []
    for cause in case.get("root_causes", []):
        pair = RootCause.model_validate(cause)
        truth.append({"fault_type": pair.fault_type, "resource_id": pair.resource_id, "resource": cause["resource"]})
    detected, s0, loc, types = scored_trial(path, truth, score)
    base = {"submission": submission, "revision": revision, "trial": path.name, "task": task, "s0": s0,
            "score_status": score["score_status"], "detected_anomaly": detected}
    if not truth:
        return [base | {"fault_type": "", "resource_id": "", "family": "healthy"}]

    rows = []
    calls, plans = None, None
    for fault in truth:
        f, r = fault["fault_type"], fault["resource_id"]
        spec = definitions[f]
        row = base | {"fault_type": f, "resource_id": r, "family": spec["family"],
                      "s3": "yes" if r in loc else "no", "s4": "yes" if f in types else "no"}
        prior = original.get((submission,path.name,f,r)) if original else None
        if prior is not None:
            row.update({k: prior[k] for k in ("s1", "s1_call_rows", "s2", "s2_layer", "s2_evidence_rows", "s2_reason", "s2_protocol")})
            row["s1"] = "yes" if prior["s1"] in {"1", "yes"} else "no"
            rows.append(row)
            continue
        if calls is None:
            calls = read_calls(path / "messages.jsonl")
        hits = hit_rows(calls, fault["resource"])
        row.update(s1="yes" if hits else "no", s1_call_rows=json.dumps(hits))
        if plans is None:
            try:
                plans = row_plans(case, release="0.2.0")
            except Exception:
                plans = []
        params, expected = load_injection(path / "nika.jsonl", f, case)
        s2, evidence, reason = classify(calls, f, fault["resource"], case, task,
                                        spec["deterministic_feasibility"], spec["family"], plans, params, expected)
        if reason == "no_conclusive_witness_in_relevant_probes" and not hits:
            s2, reason = "no", "no_s1_or_matched_witness"
        row.update(s2=s2 if s2 != "unresolved" else "pending",
                   s2_layer="static" if s2 != "unresolved" else "model",
                   s2_evidence_rows=json.dumps(evidence), s2_reason=reason, s2_protocol="harness_static")
        rows.append(row)
    return rows


def build():
    definitions = {r["fault_type"]: r for r in read_csv("witness_feasibility.csv")}
    original = {(r["submission"],r["trial"],r["fault_type"],r["resource_id"]):r for r in adjudications()}
    rows = []
    queue = []
    for item in read_csv(pairs.OUT/"trial_inventory.csv"):
        sub, trial = item["submission"], item["trial"]
        rev = item["revision_candidates"][0]
        case = pairs.CATALOGS[rev][item["fingerprint"]]
        path = pairs.TRAJ/sub/"trials"/trial
        original_score = json.loads((pairs.SCORES/pairs.ALIASES.get(sub,sub)/"results/trials"/trial/"result.json").read_text())
        for row in trial_stages(path, sub, rev, case, original_score, definitions, original):
            if row.get("s2") == "pending":
                queue.append(row | {"s1": "1" if row["s1"] == "yes" else "0"})
            rows.append(row)
    fields = list(dict.fromkeys(k for r in rows for k in r))
    write_csv(pairs.OUT/"stages.csv",fields,rows)
    write_csv(pairs.OUT/"model_queue.csv",list(queue[0]),queue)
    print("fault-resource stages",len([r for r in rows if r["fault_type"]]),"model queue",len(queue))
    paired(rows)


def paired(rows):
    by_trial=defaultdict(list)
    for r in rows:
        by_trial[r["submission"],r["trial"]].append(r)
    groups=defaultdict(list)
    transitions=Counter()
    family_transitions=Counter()
    lower, upper = Counter(), Counter()
    for r in read_csv(pairs.OUT/"rca_pairs.csv"):
        left=by_trial[r["left_submission"],r["left_trial"]]
        right=by_trial[r["right_submission"],r["right_trial"]]
        groups[r["comparison"],"CC"].extend(left)
        groups[r["comparison"],"other"].extend(right)
        b={(s["fault_type"],s["resource_id"]):s for s in right}
        for a in left:
            k=(a["fault_type"],a["resource_id"])
            y=b[k]
            if k[0]:
                before, after = earliest_failure(a), earliest_failure(y)
                transitions[r["comparison"],before,after]+=1
                family_transitions[r["comparison"],a["family"],before,after]+=1
                options = {(x,z) for x in possible_first_failures(a) for z in possible_first_failures(y)}
                for x,z in options:
                    upper[r["comparison"],x,z] += 1
                if len(options) == 1:
                    x,z = next(iter(options))
                    lower[r["comparison"],x,z] += 1
    result=[{"comparison":c,"side":s,**distribution(rows)} for (c,s),rows in sorted(groups.items())]
    write_csv(pairs.OUT/"funnel.csv",list(result[0]),result)
    result=[{"comparison":c,"cc_first_failure":a,"other_first_failure":b,"fault_resource_pairs":n}
            for (c,a,b),n in sorted(transitions.items())]
    write_csv(pairs.OUT/"stage_transitions.csv",list(result[0]),result)
    result=[{"comparison":c,"fault_family":family,"cc_first_failure":a,"other_first_failure":b,
             "fault_resource_pairs":n} for (c,family,a,b),n in sorted(family_transitions.items())]
    write_csv(pairs.OUT/"family_stage_transitions.csv",list(result[0]),result)
    result=[{"comparison":c,"cc_first_failure":a,"other_first_failure":b,
             "min_pairs":lower[c,a,b],"max_pairs":n} for (c,a,b),n in sorted(upper.items())]
    write_csv(pairs.OUT/"stage_transition_bounds.csv",list(result[0]),result)


def possible_first_failures(row):
    observed = earliest_failure(row)
    if row.get("s2") != "pending" or observed != "unresolved":
        return {observed}
    return {observed, *(earliest_failure(row | {"s2":v}) for v in ("yes", "no"))}


if __name__=="__main__":
    build()
