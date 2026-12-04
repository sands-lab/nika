"""Reproduce the two GPT-6.1-Sol Table 7 rows (Claude Code, ReAct; 85 tasks x 3 trials) from this package alone.

Usage, from the package root:  python3 code/reproduce_table7.py [--check]

Inputs: trials/attempts.csv (Run B3 attempts; `selected` marks the attempt the merge uses), the Run B trial-1 rows of
trials/selected-255x2.csv, and configs/gpt-6.1-sol-reference-price.json. The computation follows
compute_agent_cis.py (load_run_b3, task_totals, token_medians, ref_cost, the RCA bootstrap with
random.Random(0), 10,000 task resamples, equal-tail linear percentiles). --check compares with tables/table7-rows.csv.
"""

import argparse
import csv
import json
import math
import random
from collections import defaultdict
from pathlib import Path
from statistics import median

ARMS = ("wp5_run_b3_gpt61_claude_code", "wp5_run_b3_gpt61_react")
B, SEED, ALPHA = 10_000, 0, 0.025


def read_csv(path):
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def num(value):
    return float(value) if value not in ("", None) else None


def score(value):
    return max(0.0, float(value)) if value not in ("", None) else 0.0


def trials(package):
    """510 records: Run B3 selected attempts from attempts.csv, Run B t01 rows from selected-255x2.csv."""
    out = defaultdict(dict)
    b3 = [r for r in read_csv(package / "trials/attempts.csv") if r["selected"] == "true"]
    listed = read_csv(package / "trials/selected-255x2.csv")
    keys_b3 = {(r["arm_id"], r["case_key"], int(r["trial_index"])) for r in b3}
    keys_list = {(r["arm_id"], r["case_key"], int(r["trial_index"])) for r in listed if r["source"] == "run_b3"}
    if keys_b3 != keys_list or len(b3) != len(keys_b3):
        raise SystemExit("attempts.csv selection and selected-255x2.csv disagree")
    rows = [{**r, "in_tokens": r["eval_in_tokens"], "out_tokens": r["eval_out_tokens"]} for r in b3]
    rows += [r for r in listed if r["source"] == "run_b"]
    for r in rows:
        healthy = r["healthy"] == "true"
        submitted = r["score_status"] == "scored"
        det = score(r["detection"])
        record = {"det": det, "loc": score(r["localization_f1"]), "rca_f1": score(r["rca_f1"]),
                  "type_f1": score(r["fault_type_f1"]), "steps": num(r["steps"]), "tools": num(r["tool_calls"]),
                  "healthy": healthy, "submitted": submitted, "alarm": (det == 0) if healthy and submitted else None,
                  "input": num(r["in_tokens"]), "output": num(r["out_tokens"]), "minutes": float(r["minutes"])}
        slot = (r["case_key"], int(r["trial_index"]))
        if slot[1] in out[r["arm_id"]].get(slot[0], {}):
            raise SystemExit(f"Duplicate slot {r['arm_id']} {slot}")
        out[r["arm_id"]].setdefault(slot[0], {})[slot[1]] = record
    return out


def percentile(values, q):
    idx = q * (len(values) - 1)
    low = int(idx)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (idx - low)


def row(tasks, quote):
    keys = sorted(tasks)
    if len(keys) != 85 or any(sorted(tasks[k]) != [1, 2, 3] for k in keys):
        raise SystemExit("Expected 85 tasks with trials 1-3")
    flat = [tasks[k][i] for k in keys for i in (1, 2, 3)]
    mean = lambda name: 100 * sum(t[name] for t in flat) / len(flat)
    alarms = [t["alarm"] for t in flat if t["alarm"] is not None]
    pass3 = sum(all(tasks[k][i]["rca_f1"] == 1 for i in (1, 2, 3)) for k in keys)
    pairs = {}
    for k in keys:
        for i in (1, 2, 3):
            t = tasks[k][i]
            if t["input"] is None or t["output"] is None or (t["input"] == t["output"] == 0 and (t["steps"] or t["tools"])):
                continue
            pairs.setdefault(k, []).append((t["input"], t["output"]))
    known = sum(len(p) for p in pairs.values())
    means = [tuple(round(sum(x) / len(x)) for x in zip(*p)) for p in pairs.values()] if known >= 0.8 * len(flat) else []
    task_rca = [sum(tasks[k][i]["rca_f1"] for i in (1, 2, 3)) / 3 for k in keys]
    rng = random.Random(SEED)
    n = len(task_rca)
    draws = sorted(sum(task_rca[rng.randrange(n)] for _ in range(n)) / n for _ in range(B))
    return {
        "det": mean("det"), "loc": mean("loc"), "rca_f1": mean("rca_f1"),
        "rca_f1_lo": 100 * percentile(draws, ALPHA), "rca_f1_hi": 100 * percentile(draws, 1 - ALPHA),
        "pass3": 100 * pass3 / len(keys), "fa": 100 * sum(alarms) / len(alarms), "fa_denominator": len(alarms),
        "type_f1": mean("type_f1"), "submitted": 100 * sum(t["submitted"] for t in flat) / len(flat),
        "steps": sum(t["steps"] for t in flat if t["steps"] is not None) / sum(t["steps"] is not None for t in flat),
        "tools": sum(t["tools"] for t in flat if t["tools"] is not None) / sum(t["tools"] is not None for t in flat),
        "in_tokens_median_k": median(m[0] for m in means) / 1e3 if means else None,
        "out_tokens_median_k": median(m[1] for m in means) / 1e3 if means else None,
        "token_trials": known, "token_trials_total": len(flat),
        "min_median": median(t["minutes"] for t in flat),
        "usd_median": median((i * quote["input"] + o * quote["output"]) / 1e6 for i, o in means) if means else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    quote = json.loads((args.package / "configs/gpt-6.1-sol-reference-price.json").read_text())["quote"]
    data = trials(args.package)
    expected = {r["arm_id"]: r for r in read_csv(args.package / "tables/table7-rows.csv")} if args.check else {}
    failed = False
    for arm in ARMS:
        result = row(data[arm], quote)
        print(f"{arm}: RCA {result['rca_f1']:.1f} [{result['rca_f1_lo']:.1f}, {result['rca_f1_hi']:.1f}]  "
              f"Pass^3 {result['pass3']:.1f}  FA {result['fa']:.1f} (n={result['fa_denominator']})  "
              f"Det {result['det']:.1f}  Loc {result['loc']:.1f}  steps {result['steps']:.2f}  tools {result['tools']:.2f}  "
              f"in/out {result['in_tokens_median_k']:.1f}k/{result['out_tokens_median_k']:.2f}k  "
              f"min {result['min_median']:.2f}  USD {result['usd_median']:.3f}")
        if args.check:
            for name, value in result.items():
                want = float(expected[arm][name])
                if not math.isclose(value, want, rel_tol=1e-9, abs_tol=1e-9):
                    print(f"  MISMATCH {name}: package {value!r} vs table7-rows.csv {want!r}")
                    failed = True
    if args.check:
        print("check: " + ("FAILED" if failed else "all Table 7 fields match tables/table7-rows.csv"))
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
