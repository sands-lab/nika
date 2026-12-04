import csv
import json
import os
import sys
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

root = Path(__file__).resolve().parent
commit = "543fcae713ea58f3c3021ac6a5f74333a180cad1"
model = "deepseek/deepseek-v4-pro-0813"
label = sys.argv[1] if len(sys.argv) == 2 else "ReAct"
assert label in {"ReAct", "ClaudeCode"}
harness = "byo.langgraph" if label == "ReAct" else "cli.claude"
max_tokens = 32768 if label == "ReAct" else 8192
with (root / "case-mapping.csv").open() as file:
    mapping = list(csv.DictReader(file))
excluded = {row["new_case_key"] for row in mapping if row["status"] == "excluded"}
assert len(mapping) == 85 and len(excluded) == 8

with (root / "attack-by-wp3b" / f"summary-{label}.csv").open() as file:
    external = list(csv.DictReader(file))
by_case = defaultdict(list)
for row in external:
    by_case[row["case_key"]].append(row)
assert set(by_case) == excluded
assert all(sum(row["score_status"]=="scored" for row in rows)==1 for rows in by_case.values())
receipts = defaultdict(list)
closeouts = defaultdict(list)
raw_usage = (root / "attack-by-wp3b/usage.jsonl").read_text()
for line in raw_usage.splitlines(keepends=True):
    if not line.endswith("\n"):
        continue
    entry = json.loads(line)
    if entry.get("harness") != harness:
        continue
    if entry["event"] == "request":
        receipts[entry["trial"]].append(entry)
    elif entry["event"] == "key_after":
        closeouts[entry["trial"]].append((entry,receipts.pop(entry["trial"],[])))

with (root / "summary-wp7.csv").open() as file:
    reader = csv.DictReader(file)
    fields = list(dict.fromkeys(reader.fieldnames + ["run_by", "coverage_77_wp7_8_wp3b", "prior_attempt_path", "prior_attempt_outcome"]))
    combined = {row["task_id"]: dict(row, run_by="WP7", coverage_77_wp7_8_wp3b="77 WP7 + 8 WP3b")
                for row in reader if row["harness"] == harness}
assert len(combined) == 85 and excluded <= combined.keys()
assert {case for case,row in combined.items() if row["status"] == "not_run_by_wp7"} == excluded

for row in combined.values():
    for field in ("result_path", "prior_attempt_path"):
        path = row[field]
        if path and Path(path).is_absolute():
            _, delimiter, relative = path.partition("/results/")
            assert delimiter and relative
            row[field] = str(Path("results") / relative)

for case, attempts in by_case.items():
    row = next(item for item in attempts if item["score_status"] == "scored")
    trial = case + "__t01"
    retry = row["trial_id"] == trial + " (retry1)"
    assert row["trial_id"] == (trial + " (retry1)" if retry else trial)
    assert len(attempts) == (2 if retry else 1)
    assert (row["model"], row["harness"], row["nika_git_commit"],row["score_status"]) == (
        model, harness, commit, "scored")
    attempt_dir = label + ("-retry1" if retry else "")
    result_root = root / "results/attack-by-wp3b" / attempt_dir / trial
    trial_root = result_root / "trials" / trial
    job = json.loads((result_root / "run.json").read_text())
    state = json.loads((trial_root / "run.json").read_text())
    metrics = json.loads((trial_root / "eval_metrics.json").read_text())
    assert tuple(job[k] for k in ("model", "agent_type", "nika_git_commit", "split",
                                   "max_tokens", "max_steps", "agent_timeout_sec",
                                   "case_timeout_sec", "reasoning_effort")) == (
        model, harness, commit, "test", max_tokens, 100, 14400, 15000, "medium")
    assert (state["trial_id"], state["outcome"], state["nika_git_commit"]) == (
        trial, row["outcome"],commit)
    for key in ("detection_score", "localization_f1", "rca_f1", "steps", "tool_calls",
                "in_tokens", "out_tokens"):
        assert Decimal(row[key]) == Decimal(str(metrics[key]))
    billing_attempts = closeouts[trial]
    assert len(billing_attempts) == len(attempts)
    total_known = Decimal(0)
    unknown_count = 0
    unknown_by_provider = Counter()
    providers = set()
    for billing, entries in billing_attempts:
        assert len(entries) == billing["request_count"]
        unknown = sum(entry.get("cost_usd") is None for entry in entries)
        assert unknown == billing["unknown_requests"]
        cost = sum(Decimal(entry["cost_usd"]) for entry in entries if entry.get("cost_usd") is not None)
        assert cost == Decimal(billing["receipt_cost_usd"])
        total_known += cost
        unknown_count += unknown
        unknown_by_provider.update(entry.get("provider") or "unreported" for entry in entries
                                   if entry.get("cost_usd") is None)
        providers.update(entry["provider"] for entry in entries if entry.get("provider"))
    scored_billing, scored_entries = billing_attempts[-1]
    assert len(scored_entries) == int(row["requests"])
    assert abs(Decimal(scored_billing["receipt_cost_usd"])-Decimal(row["cost_usd"]))<=Decimal("0.000001")
    if "known_cost_usd" in fields:
        combined[case].update(known_cost_usd=str(total_known), unknown_cost_requests=unknown_count)
    if "unknown_cost_by_provider" in fields:
        combined[case]["unknown_cost_by_provider"] = json.dumps(unknown_by_provider,sort_keys=True)
    if retry:
        original = root / "results/attack-by-wp3b" / label / trial / "trials" / trial
        assert json.loads((original / "run.json").read_text())["outcome"] == "endpoint_failed"
        combined[case]["prior_attempt_path"] = str(original.relative_to(root))
        combined[case]["prior_attempt_outcome"] = "endpoint_failed"
    combined[case].update(
        status="run_by_wp3b", run_by="WP3b", host="host-a",
        detection_score=row["detection_score"], localization_f1=row["localization_f1"],
        rca_f1=row["rca_f1"], steps=row["steps"], tool_calls=row["tool_calls"],
        input_tokens=row["in_tokens"], output_tokens=row["out_tokens"], cost_usd=str(total_known) if not unknown_count else "",
        elapsed_sec=row["agent_elapsed_sec"], providers="; ".join(sorted(providers)),
        result_path=str(trial_root.relative_to(root)),
    )

assert sum(row["run_by"] == "WP7" for row in combined.values()) == 77
assert sum(row["status"] == "run_by_wp3b" for row in combined.values()) == 8
with NamedTemporaryFile(mode="w", newline="", dir=root, delete=False) as file:
    writer = csv.DictWriter(file, fieldnames=fields)
    writer.writeheader()
    writer.writerows(combined.values())
os.replace(file.name, root / f"summary-{label}.csv")
