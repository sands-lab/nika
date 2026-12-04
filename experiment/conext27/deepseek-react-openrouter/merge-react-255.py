"""Publish the release catalog's three ReAct slots with their source evidence."""

import csv
import json
import os
import re
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

root = Path(__file__).resolve().parent
revision = "543fcae713ea58f3c3021ac6a5f74333a180cad1"
model = "deepseek/deepseek-v4-pro-0813"
harness = "byo.langgraph"
scores = ("detection_score", "localization_f1", "rca_f1")


def read_csv(path):
    with path.open(newline="") as file:
        return list(csv.DictReader(file))


mapping = read_csv(root / "case-mapping.csv")
included = {row["new_case_key"] for row in mapping if row["status"] == "included"}
excluded = {row["new_case_key"] for row in mapping if row["status"] == "excluded"}
assert len(mapping) == 85 and len(included) == 77 and len(excluded) == 8
catalog = [row["new_case_key"] for row in mapping]
first = {r["task_id"]: r for r in read_csv(root/"summary-ReAct.csv")}
assert set(catalog) == first.keys()

merged = {}
for case, row in first.items():
    state = json.loads((root/row["result_path"]/"run.json").read_text())
    merged[case,1] = dict(row, trial=1, trial_id=f"{case}__t01",
        outcome=row["status"], runner_outcome=state["outcome"], in_tokens=row["input_tokens"],
        out_tokens=row["output_tokens"])
followup = root / "summary-ReAct-followup.csv"
if followup.is_file():
    records = read_csv(followup)
    assert len(records) == 154
    for row in records:
        case, number = row["task_id"], int(row["trial"])
        assert case in included and number in (2,3)
        merged[case,number] = dict(row)

external = root / "attack-by-wp3b"
for table in sorted(external.glob("summary-ReAct*.csv")):
    for row in read_csv(table):
        name = row["trial_id"]
        match = re.fullmatch(r"(.+)__t0([23])( \(retry1\))?",name)
        if not match or row["score_status"] != "scored":
            continue
        case, number, retry = match.groups()
        number = int(number)
        if ((case,number) in merged or case not in excluded or
                (row["model"],row["harness"],row["nika_git_commit"]) != (model,harness,revision)):
            continue
        trial = f"{case}__t{number:02d}"
        branches = root / "results/attack-by-wp3b"
        for state in sorted(branches.glob(f"ReAct*/{trial}/trials/{trial}/run.json")):
            if (("retry" in state.parent.parent.parent.parent.name.lower()) != bool(retry)):
                continue
            identity = json.loads((state.parent.parent.parent/"run.json").read_text())
            trial_state = json.loads(state.read_text())
            expected = (model,harness,revision,100,32768,14400,15000,"medium")
            if tuple(identity.get(k) for k in ("model","agent_type","nika_git_commit","max_steps",
                                              "max_tokens","agent_timeout_sec","case_timeout_sec",
                                              "reasoning_effort")) != expected:
                continue
            metrics = json.loads((state.parent/"eval_metrics.json").read_text())
            if (trial_state.get("outcome") != row["outcome"]
                    or not all(Decimal(str(metrics[k])) == Decimal(row[k]) for k in scores)):
                continue
            receipt_lines = (external/"usage.jsonl").read_text().splitlines(keepends=True)
            close = [v for line in receipt_lines if line.endswith("\n")
                     if (v := json.loads(line)).get("trial") == trial and v.get("event") == "key_after"
                     and v.get("harness") == harness]
            if len(close) != (2 if retry else 1) or int(row["requests"]) != close[-1]["request_count"]:
                continue
            known = sum((Decimal(str(c["receipt_cost_usd"])) for c in close), Decimal(0))
            unknown = sum(c["unknown_requests"] for c in close)
            assert abs(Decimal(str(close[-1]["receipt_cost_usd"])) - Decimal(row["cost_usd"])) <= Decimal("0.000001")
            prior = {}
            if retry:
                original = branches/"ReAct"/trial/"trials"/trial
                prior_state = json.loads((original/"run.json").read_text())
                assert prior_state["trial_id"] == trial and prior_state["outcome"] == "infra_failed"
                assert close[0]["request_count"] == 0
                prior = dict(prior_attempt_path=str(original.relative_to(root)),
                             prior_attempt_outcome=prior_state["outcome"])
            merged[case,number] = dict(row, task_id=case, trial_id=trial, trial=number,
                run_by="WP3b", outcome="run_by_wp3b", runner_outcome=row["outcome"],
                output_cap_failed=0, known_cost_usd=known, unknown_cost_requests=unknown,
                elapsed_sec=row["agent_elapsed_sec"],
                host=row.get("host") or close[-1].get("host") or "host-a",
                checkout_path=row.get("checkout_path") or close[-1].get("checkout_path")
                    or str(root/"attack-by-wp3b/nika"),
                result_path=str(state.parent.relative_to(root)), **prior)
            break

fields = ("model","harness","task_id","trial_id","trial","run_by","outcome","runner_outcome",
          "output_cap_failed",*scores,"steps","tool_calls","in_tokens","out_tokens","known_cost_usd",
          "unknown_cost_requests","elapsed_sec","providers","host","result_path",
          "prior_attempt_outcome","prior_attempt_path")
published = []
with NamedTemporaryFile(mode="w",newline="",dir=root,delete=False) as output:
    writer = csv.DictWriter(output,fieldnames=fields,extrasaction="ignore")
    writer.writeheader()
    for number in (1,2,3):
        for case in catalog:
            record = merged.get((case,number),dict(task_id=case,trial=number,
                trial_id=f"{case}__t{number:02d}",run_by="WP3b" if case in excluded else "WP7",
                outcome="pending_external" if case in excluded else "pending"))
            record = dict(record,model=model,harness=harness)
            writer.writerow(record)
            published.append(record)
os.replace(output.name,root/"summary-ReAct-255.csv")

primary_case = next(
    event["task"] for line in (root/"results/scored-admissions.jsonl").read_text().splitlines()
    if (event := json.loads(line)).get("event") == "launch" and event.get("harness") == harness
)
install_roots = {
    "host-a": "runs/nika",
    "host-c": "runs/nika",
    "host-d": "runs/nika",
    "host-b": "runs/wp7/nika",
}


def source_identity(path, slot):
    trial_root = root/path
    run_root = trial_root.parent.parent
    path = run_root/"run.json"
    identity = json.loads(path.read_text())
    trial_state = json.loads((trial_root/"run.json").read_text())
    original_trial = Path(trial_state["session_dir"])
    assert original_trial.name == trial_state["trial_id"] == slot
    assert identity["run_id"] == trial_state["benchmark_run_id"]
    assert tuple(identity[k] for k in ("model","agent_type","nika_git_commit")) == (model,harness,revision)
    return identity["run_id"], original_trial.parent.parent, run_root, path


provenance_fields = (
    "task_id","trial","trial_id","installation","host","checkout_path","outcome","scored",
    "main_run_root","original_run_id","original_run_root","run_root","run_json",
    "prior_attempt_original_run_id","prior_attempt_original_run_root","prior_attempt_run_root",
)
with NamedTemporaryFile(mode="w",newline="",dir=root/"leaderboard",delete=False) as output:
    writer = csv.DictWriter(output,fieldnames=provenance_fields)
    writer.writeheader()
    for row in published:
        producer = row["run_by"]
        host = row.get("host","")
        main = (row["task_id"],row["trial"]) == (primary_case,1)
        checkout = (row.get("checkout_path") or
                    (str(root/"attack-by-wp3b/nika") if producer == "WP3b" and row["trial"] == 1 else
                     install_roots.get(host,"") if producer == "WP7" else ""))
        source = dict(task_id=row["task_id"],trial=row["trial"],trial_id=row["trial_id"],
                      installation=producer,host=host,checkout_path=checkout,
                      outcome=row["outcome"],scored=int(all(row.get(k) not in (None,"") for k in scores)),
                      main_run_root=int(main))
        if row.get("result_path"):
            rid, original, collected, identity_path = source_identity(row["result_path"],row["trial_id"])
            source.update(original_run_id=rid,original_run_root=original,run_root=collected,run_json=identity_path)
        if row.get("prior_attempt_path"):
            rid, original, collected, _ = source_identity(row["prior_attempt_path"],row["trial_id"])
            source.update(prior_attempt_original_run_id=rid,prior_attempt_original_run_root=original,
                          prior_attempt_run_root=collected)
        writer.writerow(source)
os.replace(output.name,root/"leaderboard/source_runs.csv")
