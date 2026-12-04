#!/usr/bin/env python3
"""Recompute the DeepSeek-V4-Pro & DSH rows of paper Table 2 (tab:agents) and Table 7 (tab:agent-details).

Run from the package root with the standard library only:
    python3 -B code/reproduce_table7.py [--check]

Inputs: trials/trials.csv (255 selected slots) and configs/pricing-quote.json.
Outputs: tables/table2-dsh-row.csv, tables/table7-dsh-row.csv, tables/per-task.csv.
The rules follow agents/scripts/compute_agent_cis.py (load_dsh, task_totals, metric_columns,
token_medians, ref_cost) in the NIKA_CoNEXT_Experiment workspace: 85 tasks x 3 planned trials,
missing scores count as zero, 95% task-level bootstrap with 10,000 resamples and seed 0.
"""

import csv
import json
import random
import sys
from collections import defaultdict
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[1]
B, SEED, ALPHA, PLANNED = 10_000, 0, 0.025, 3
EXPECTED = dict(det=92.5, loc=82.5, rca_f1=72.2, pass3=55.3, fa=45.8, steps=22.6, tools=48.2,
                err=0.24, min_median=14.7, usd_median=0.247)
PRINTED_TOKENS = dict(in_k_plain_mean=1128, out_k_plain_mean=43.1)


def num(value):
    return float(value) if value not in ("", None) else None


def zero(value):
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0


def percentile(values, q):
    idx = q * (len(values) - 1)
    low = int(idx)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (idx - low)


def interval(samples):
    ordered = sorted(s for s in samples if s == s)
    return (percentile(ordered, ALPHA), percentile(ordered, 1 - ALPHA)) if ordered else (None, None)


def load():
    with (ROOT / "trials/trials.csv").open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    tasks = defaultdict(dict)
    for r in rows:
        healthy, submitted = r["healthy"] == "true", r["submitted"] == "true"
        rec = dict(det=zero(r["detection_score"]), loc=zero(r["localization_f1"]), rca_f1=zero(r["rca_f1"]),
                   type_f1=zero(r["fault_type_f1"]), steps=num(r["steps"]), tools=num(r["tool_calls"]),
                   err=num(r["tool_errors"]), healthy=healthy, submitted=submitted,
                   input=num(r["in_tokens"]), output=num(r["out_tokens"]), wall=num(r["wall_seconds"]),
                   cost=num(r["cost_usd"]))
        rec["alarm"] = (rec["det"] == 0) if healthy and submitted else None
        index = int(r["trial_index"])
        assert 1 <= index <= PLANNED and index not in tasks[r["case_key"]]
        tasks[r["case_key"]][index] = rec
    if len(rows) != 255 or len(tasks) != 85:
        raise SystemExit(f"expected 255 slots on 85 tasks, got {len(rows)}/{len(tasks)}")
    return {k: [v.get(i) for i in range(1, PLANNED + 1)] for k, v in sorted(tasks.items())}


def totals(tasks):
    """Per-task (numerator, denominator) pairs, as in compute_agent_cis.task_totals."""
    out = defaultdict(list)
    for key, slots in tasks.items():
        trials = [t for t in slots if t is not None]
        healthy = trials[0]["healthy"]
        perfect = sum(t["rca_f1"] == 1 for t in trials)
        for name in ("det", "loc", "rca_f1", "type_f1"):
            out[name].append((sum(t[name] for t in trials), PLANNED))
        for name in ("steps", "tools", "err"):
            known = [t[name] for t in trials if t[name] is not None]
            out[name].append((sum(known), len(known)))
        alarms = [t["alarm"] for t in trials if t["alarm"] is not None]
        out["fa"].append((sum(alarms), len(alarms)))
        out["pass3"].append((float(perfect == 3), 1))
        out["submitted"].append((sum(t["submitted"] for t in trials), PLANNED))
        out["fault_rca_f1"].append((0 if healthy else sum(t["rca_f1"] for t in trials), 0 if healthy else PLANNED))
    return out


def task_token_means(tasks):
    means = []
    for slots in tasks.values():
        pairs = [(t["input"], t["output"]) for t in slots if t and t["input"] is not None and t["output"] is not None]
        means.append(tuple(round(sum(x) / len(x)) for x in zip(*pairs)))
    return means


def main():
    tasks = load()
    rng = random.Random(SEED)
    n = len(tasks)
    draws = [[rng.randrange(n) for _ in range(n)] for _ in range(B)]
    per_task = totals(tasks)
    row = {}
    for name, pairs in per_task.items():
        scale = 1 if name in ("steps", "tools", "err") else 100
        num_sum, den_sum = sum(p[0] for p in pairs), sum(p[1] for p in pairs)
        point = scale * num_sum / den_sum if den_sum else None
        if name == "rca_f1":  # compute_agent_cis.rca_draws: mean of per-task means in draw order
            values = [p[0] / PLANNED for p in pairs]
            samples = [sum(values[i] for i in d) / n for d in draws]
        else:
            samples = []
            for d in draws:
                den = sum(pairs[i][1] for i in d)
                samples.append(sum(pairs[i][0] for i in d) / den if den else float("nan"))
        lo, hi = interval(samples)
        row[name] = point
        row[f"{name}_ci_half_width"] = scale * (hi - lo) / 2 if lo is not None else None
        row[f"{name}_denominator"] = den_sum
    trials = [t for slots in tasks.values() for t in slots if t]
    row["min_median"] = median(t["wall"] for t in trials if t["wall"] is not None) / 60
    means = task_token_means(tasks)
    row["in_k_median_of_task_means"] = median(m[0] for m in means) / 1e3
    row["out_k_median_of_task_means"] = median(m[1] for m in means) / 1e3
    row["in_k_plain_mean"] = sum(t["input"] for t in trials) / len(trials) / 1e3
    row["out_k_plain_mean"] = sum(t["output"] for t in trials) / len(trials) / 1e3
    pricing = json.loads((ROOT / "configs/pricing-quote.json").read_text())
    quote = sorted(pricing["quotes"], key=lambda q: q["retrieved"])[-1]
    row["usd_median"] = median((i * quote["input"] + o * quote["output"]) / 1e6 for i, o in means)
    row["billed_usd_median_of_task_means"] = median(
        sum(t["cost"] for t in slots if t) / len([t for t in slots if t]) for slots in tasks.values())
    row["billed_usd_total"] = sum(t["cost"] for t in trials)
    row["usd_quote"] = f"input {quote['input']} / output {quote['output']} USD per 1M tokens, retrieved {quote['retrieved']}"

    table2 = dict(model="DeepSeek-V4-Pro", harness="DSH",
                  det=round(row["det"], 1), det_ci=round(row["det_ci_half_width"], 1),
                  loc=round(row["loc"], 1), loc_ci=round(row["loc_ci_half_width"], 1),
                  rca=round(row["rca_f1"], 1), rca_ci=round(row["rca_f1_ci_half_width"], 1),
                  pass3=round(row["pass3"], 1), pass3_ci=round(row["pass3_ci_half_width"], 1),
                  fa=round(row["fa"], 1), fa_denominator=int(row["fa_denominator"]),
                  steps=round(row["steps"], 1), tools=round(row["tools"], 1))
    table7 = dict(model="DeepSeek-V4-Pro", harness="DSH",
                  rca=table2["rca"], rca_ci=table2["rca_ci"], pass3=table2["pass3"], pass3_ci=table2["pass3_ci"],
                  fa=table2["fa"], steps=table2["steps"], tools=table2["tools"], err=round(row["err"], 2),
                  in_k_plain_mean=round(row["in_k_plain_mean"], 1), out_k_plain_mean=round(row["out_k_plain_mean"], 1),
                  in_k_median_of_task_means=round(row["in_k_median_of_task_means"], 2),
                  out_k_median_of_task_means=round(row["out_k_median_of_task_means"], 3),
                  min_median=round(row["min_median"], 1), usd_median=round(row["usd_median"], 3),
                  fault_rca_f1=round(row["fault_rca_f1"], 1), type_f1=round(row["type_f1"], 1),
                  submitted_pct=round(row["submitted"], 1),
                  billed_usd_median_of_task_means=round(row["billed_usd_median_of_task_means"], 3),
                  billed_usd_total=round(row["billed_usd_total"], 4), usd_quote=row["usd_quote"])
    out = ROOT / "tables"
    out.mkdir(exist_ok=True)
    for name, data in (("table2-dsh-row.csv", table2), ("table7-dsh-row.csv", table7)):
        with (out / name).open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(data), lineterminator="\n")
            writer.writeheader()
            writer.writerow(data)
    with (out / "per-task.csv").open("w", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(["case_key", "healthy", "det_mean", "loc_mean", "rca_f1_mean", "pass3", "steps_mean",
                         "tools_mean", "tool_errors_mean", "in_tokens_task_mean", "out_tokens_task_mean",
                         "reference_usd_task_mean", "wall_minutes_median"])
        for (key, slots), (i, o) in zip(tasks.items(), means):
            ts = [t for t in slots if t]
            writer.writerow([key, str(ts[0]["healthy"]).lower(), round(sum(t["det"] for t in ts) / PLANNED, 6),
                             round(sum(t["loc"] for t in ts) / PLANNED, 6), round(sum(t["rca_f1"] for t in ts) / PLANNED, 6),
                             int(all(t["rca_f1"] == 1 for t in ts)), round(sum(t["steps"] for t in ts) / len(ts), 4),
                             round(sum(t["tools"] for t in ts) / len(ts), 4), round(sum(t["err"] for t in ts) / len(ts), 4),
                             i, o, round((i * quote["input"] + o * quote["output"]) / 1e6, 6),
                             round(median(t["wall"] for t in ts) / 60, 4)])
    print(json.dumps(dict(table2=table2, table7=table7), indent=2))
    if "--check" in sys.argv:
        got = dict(det=table2["det"], loc=table2["loc"], rca_f1=table2["rca"], pass3=table2["pass3"], fa=table2["fa"],
                   steps=table2["steps"], tools=table2["tools"], err=table7["err"], min_median=table7["min_median"],
                   usd_median=table7["usd_median"])
        bad = {k: (got[k], v) for k, v in EXPECTED.items() if got[k] != v}
        tokens = dict(in_k_plain_mean=round(row["in_k_plain_mean"]), out_k_plain_mean=table7["out_k_plain_mean"])
        bad.update({k: (tokens[k], v) for k, v in PRINTED_TOKENS.items() if tokens[k] != v})
        if bad:
            raise SystemExit(f"mismatch with the paper values: {bad}")
        print("All Table 2 and Table 7 DSH values match the paper.")


if __name__ == "__main__":
    main()
