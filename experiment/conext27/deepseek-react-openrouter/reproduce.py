"""Check the released score means and request charges against recorded trial rows."""

import csv
from collections import Counter
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
METRICS = ("detection","localization_f1","rca_f1")

with (ROOT/"trials/trials.csv").open(newline="") as file:
    trials = list(csv.DictReader(file))
with (ROOT/"tables/summary.csv").open(newline="") as file:
    summary = list(csv.DictReader(file))

assert len(trials) == len({r["trial_key"] for r in trials}) == 604
assert sum(r["selected_attempt"]=="true" for r in trials)==598
assert Counter(r["config_id"] for r in trials if r["status"]=="not_run")=={"dsh":164}
assert sum(bool(r["retry_of"]) for r in trials)==6
assert sum(r["run_by"]=="run_by_wp3b" for r in trials)==55

for item in summary:
    matching = [r for r in trials if r["config_id"]==item["config_id"]
                and (not item["trial_index"] or r["trial_index"]==item["trial_index"])]
    if item["scope"] == "wp7_partial":
        matching = [r for r in matching if r["run_by"] == "wp7"]
    if item["scope"] == "wp3b_partial":
        matching = [r for r in matching if r["run_by"] == "run_by_wp3b"]
    scored = [r for r in matching if r["selected_attempt"]=="true"
              and all(r[k] for k in METRICS)]
    assert len(scored)==int(item["scored_slots"])
    means = {k:sum(Decimal(r[k]) for r in scored)/len(scored) for k in METRICS}
    known = sum((Decimal(r["known_cost_usd"]) for r in matching if r["known_cost_usd"]),Decimal(0))
    for field, value in means.items():
        assert abs(value-Decimal(item[field]))<=Decimal("0.0000005"), (item["config_id"],item["trial_index"],field)
    assert known==Decimal(item["known_cost_usd"]), (item["config_id"],item["trial_index"],known,item["known_cost_usd"])
    print(item["config_id"],item["trial_index"] or "all",len(scored),
          *(f"{means[k]:.6f}" for k in METRICS), f"known USD {known}")

with (ROOT / "tables/dsh-final-slots.csv").open(newline="") as file:
    slots = list(csv.DictReader(file))
assert len(slots) == len({(r["case_key"], r["trial_index"]) for r in slots}) == 255
assert Counter((r["cohort"], r["status"]) for r in slots) == {
    ("wp7", "scored"): 62, ("wp7", "budget_stopped"): 8, ("wp7", "not_run"): 161,
    ("wp3b", "scored"): 10, ("wp3b", "budget_stopped"): 11, ("wp3b", "not_run"): 3,
}
assert sum(r["reused"] == "true" for r in slots) == 18
trial_by_key = {r["trial_key"]: r for r in trials}
for slot in slots:
    trial = trial_by_key[slot["trial_key"]]
    assert trial["selected_attempt"] == "true"
    if slot["status"] == "budget_stopped":
        assert trial["status"] == "infra_failed" and trial["failure_class"] == "budget_stopped"
        assert not any(trial[metric] for metric in METRICS)

dns_case = "campus_lan__dns_service_down__h88cd16fc8e7e"
react = [
    row for row in trials
    if row["config_id"] == "react" and row["selected_attempt"] == "true"
    and all(row[metric] for metric in METRICS)
]
assert len(react) == 255
assert sum(row["case_key"] == dns_case for row in react) == 3
with (ROOT / "tables/dns-fault-sensitivity.csv").open(newline="") as file:
    sensitivity = list(csv.DictReader(file))
assert len(sensitivity) == 8
for item in sensitivity:
    rows = [row for row in react if item["round"] in ("all", row["trial_index"])]
    if item["scope"] == "without_dns_service_down":
        rows = [row for row in rows if row["case_key"] != dns_case]
    else:
        assert item["scope"] == "as_recorded"
    assert len(rows) == int(item["scored_slots"])
    for metric in METRICS:
        value = sum(Decimal(row[metric]) for row in rows) / len(rows)
        field = "detection_score" if metric == "detection" else metric
        assert abs(value - Decimal(item[field])) <= Decimal("0.0000000005")
    print("react DNS sensitivity", item["round"], item["scope"], len(rows), item["rca_f1"])
