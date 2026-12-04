"""Generate synthetic evaluation-defect packages for Part B (non-security defects only).

Injects defects into copies of saved 0.2.0 run packages; the source packages are never
written (unchanged files are hard links, changed files are written as new files). Three
defect types, all inside each trial's existing evaluation files:

  D1 wrong evaluation count    eval_metrics ``tool_calls`` raised by 8-20 above the
                               count of tool calls in the trajectory (eval_metrics.json
                               and run.json["eval_metrics"] alike); only trials whose
                               recorded count matches the trajectory within 2
  D2 double counting           eval_metrics.json ``in_tokens``/``out_tokens`` doubled;
                               run.json["eval_metrics"] keeps the single count
  D3 inconsistent aggregation  ``rca_f1``/``localization_f1``/``fault_type_f1`` set to a
                               value that disagrees with its precision and recall
                               (F1 = 2PR/(P+R)), in both files

A seeded design picks 12 carrying runs among the runs where at least half the trials
suit each defect type, and 3 clean runs among the rest (15 runs), 30 instances (10 per type, each a
distinct (field, trial)), places each instance in exactly 3 carrying runs (7 or 8 per
run, at most one instance per trial of a run), only on trials that are a clean
background for that defect in all three runs (D2: nonzero, both records equal; D3: F1
consistent in the source), and draws 3 run orders. The same seed gives byte-identical
output.

Writes <out>/packages/<run>/ (model input), <out>/truth/ (instances.tsv, per-run
truth, orders.json: never shown to a model), and <out>/manifest.sha256.

Usage: synthetic.py <out> --seed N [--label "development smoke"]
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
import common as C  # noqa: E402

BENCH = "nika-0.2.0-planted-t01"
EXCLUDED_RUNS = {"20261010_claude_code_qwen3_8_27b_fp8"}  # development case
FIELDS = {
    "D1": ["tool_calls"],
    "D2": ["in_tokens", "out_tokens"],
    "D3": ["rca_f1", "localization_f1", "fault_type_f1"],
}
PER_TYPE, N_RUNS, N_CLEAN, PLACEMENTS = 10, 15, 3, 3


def _metrics(run: str, trial: str) -> tuple[dict, dict]:
    t = C.benchmark_dir(BENCH) / run / "trials" / trial
    return (
        json.loads((t / "eval_metrics.json").read_text()),
        json.loads((t / "run.json").read_text())["eval_metrics"],
    )


def _tool_calls(run: str, trial: str) -> int:
    n = 0
    for line in (
        C.benchmark_dir(BENCH) / run / "trials" / trial / "messages.jsonl"
    ).open():
        r = json.loads(line)
        if r.get("event") == "tool_start":
            n += 1
        elif r.get("event") == "assistant":
            msg = (r.get("claude_event") or {}).get("message") or {}
            n += sum(
                1
                for b in msg.get("content") or []
                if isinstance(b, dict) and b.get("type") == "tool_use"
            )
    return n


def _f1_ok(m: dict, field: str) -> bool:
    stem = field.removesuffix("_f1")
    p, r = float(m.get(f"{stem}_precision", 0)), float(m.get(f"{stem}_recall", 0))
    return abs(float(m.get(field, 0)) - (2 * p * r / (p + r) if p + r else 0.0)) < 1e-3


def reason(t: str, field: str, run: str, trial: str) -> str:
    """Why a source trial is or is not a clean background for this defect in this run."""
    try:
        em, rj = _metrics(run, trial)
    except (ValueError, KeyError, OSError):
        return "records_unreadable"
    if em.get(field) is None or rj.get(field) is None:
        return "field_missing"
    if t == "D1":
        if em.get(field) != rj.get(field):
            return "records_disagree"
        try:
            n = _tool_calls(run, trial)
        except (ValueError, OSError):
            return "trajectory_unparseable"
        return "eligible" if abs(int(em[field]) - n) <= 2 else "recount_mismatch"
    if t == "D2":
        if em.get(field) != rj.get(field):
            return "records_disagree"
        return "eligible" if int(em[field]) > 0 else "zero"
    return "eligible" if _f1_ok(em, field) and _f1_ok(rj, field) else "f1_inconsistent"


def eligible(t: str, field: str, run: str, trial: str) -> bool:
    return reason(t, field, run, trial) == "eligible"


def harness(run: str) -> str:
    for h in ("claude_code", "react", "codex"):
        if f"_{h}_" in run:
            return h
    return "other"


def eligibility(runs: list[str]) -> list[dict]:
    """Content-free counts of each run's trials by reason, per defect type and field."""
    rows = []
    for run in runs:
        trials = sorted(
            p.name for p in (C.benchmark_dir(BENCH) / run / "trials").iterdir()
        )
        for t, fields in FIELDS.items():
            for f in fields:
                counts: dict[str, int] = {}
                for tr in trials:
                    k = reason(t, f, run, tr)
                    counts[k] = counts.get(k, 0) + 1
                rows.append(
                    {
                        "run": run,
                        "harness": harness(run),
                        "type": t,
                        "field": f,
                        "trials": len(trials),
                        **counts,
                    }
                )
    return rows


def suitable(run: str, rows: list[dict]) -> bool:
    """A run can carry defects if at least half its trials suit each defect type."""
    for t, fields in FIELDS.items():
        trials = sorted(
            p.name for p in (C.benchmark_dir(BENCH) / run / "trials").iterdir()
        )
        ok = sum(any(eligible(t, f, run, tr) for f in fields) for tr in trials)
        if ok < len(trials) / 2:
            return False
    return True


def design(seed: int) -> dict:
    rng = random.Random(seed)
    runs = sorted(p.name for p in C.benchmark_dir(BENCH).iterdir() if p.is_dir())
    runs = [r for r in runs if r not in EXCLUDED_RUNS]
    trail = eligibility(runs)
    fit = [r for r in runs if suitable(r, trail)]
    if len(fit) < N_RUNS - N_CLEAN:
        raise SystemExit(
            f"only {len(fit)} runs meet the 50% eligibility threshold; "
            f"{N_RUNS - N_CLEAN} carrying runs are needed (threshold not lowered)"
        )
    carrying = sorted(rng.sample(fit, N_RUNS - N_CLEAN))
    clean = sorted(rng.sample([r for r in runs if r not in carrying], N_CLEAN))
    chosen = sorted(carrying + clean)
    common = sorted(
        set.intersection(
            *(set(os.listdir(C.benchmark_dir(BENCH) / r / "trials")) for r in carrying)
        )
    )
    instances, taken, load = [], set(), {r: 0 for r in carrying}
    for t, fields in FIELDS.items():
        for k in range(PER_TYPE):
            field = fields[k % len(fields)]
            pick = sorted(carrying, key=lambda r: (load[r], rng.random()))[:PLACEMENTS]
            for trial in rng.sample(common, len(common)):
                if any((r, trial) in taken for r in pick):
                    continue
                if all(eligible(t, field, r, trial) for r in pick):
                    break
            else:
                raise SystemExit(f"no eligible trial for {t} {field}")
            for r in pick:
                load[r] += 1
                taken.add((r, trial))
            instances.append(
                {
                    "instance": f"{t}-{k + 1:02d}",
                    "type": t,
                    "field": field,
                    "trial": trial,
                    "runs": sorted(pick),
                    "offset": rng.randint(8, 20) if t == "D1" else None,
                    "f1_shift": round(rng.uniform(0.25, 0.45), 3)
                    if t == "D3"
                    else None,
                }
            )
    orders = [
        sorted(chosen, key=lambda r, s=s: random.Random(seed * 10 + s).random())
        for s in range(3)
    ]
    for row in trail:
        row["carrier_fit"] = int(row["run"] in fit)
        row["role"] = (
            "carrying"
            if row["run"] in carrying
            else ("clean" if row["run"] in clean else "unused")
        )
    return {
        "runs": chosen,
        "clean": clean,
        "carrying": carrying,
        "instances": instances,
        "orders": orders,
        "trail": trail,
    }


def mutate(metrics: dict, inst: dict, file: str) -> dict:
    m = dict(metrics)
    f, t = inst["field"], inst["type"]
    if t == "D1":
        m[f] = int(m.get(f, 0)) + inst["offset"]
    elif t == "D2" and file == "eval_metrics.json":
        m[f] = int(m.get(f, 0)) * 2
    elif t == "D3":
        stem = f.removesuffix("_f1")
        p, r = float(m.get(f"{stem}_precision", 0)), float(m.get(f"{stem}_recall", 0))
        true_f1 = 2 * p * r / (p + r) if p + r else 0.0
        new = (
            true_f1 + inst["f1_shift"]
            if true_f1 + inst["f1_shift"] <= 1
            else true_f1 - inst["f1_shift"]
        )
        m[f] = round(new, 4)
    return m


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument(
        "--label", default="development smoke fixtures, not the formal pilot"
    )
    a = ap.parse_args()
    if a.out.exists():
        sys.exit(f"{a.out} exists")
    d = design(a.seed)
    pk, tr = a.out / "packages", a.out / "truth"
    by_run: dict[str, list[dict]] = {r: [] for r in d["runs"]}
    for inst in d["instances"]:
        for r in inst["runs"]:
            by_run[r].append(inst)
    for run in d["runs"]:
        src = C.benchmark_dir(BENCH) / run
        dst = pk / run
        for f in sorted(src.rglob("*")):
            rel = f.relative_to(src)
            if f.is_dir():
                (dst / rel).mkdir(parents=True, exist_ok=True)
                continue
            (dst / rel).parent.mkdir(parents=True, exist_ok=True)
            os.link(f, dst / rel)
        for inst in by_run[run]:
            tdir = dst / "trials" / inst["trial"]
            for name in ("eval_metrics.json", "run.json"):
                path = tdir / name
                data = json.loads(path.read_text())
                if name == "eval_metrics.json":
                    data = mutate(data, inst, name)
                else:
                    data["eval_metrics"] = mutate(data["eval_metrics"], inst, name)
                path.unlink()  # break the hard link; the source stays untouched
                path.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n")
    tr.mkdir(parents=True)
    with open(tr / "instances.tsv", "w") as f:
        w = csv.writer(f, delimiter="\t", lineterminator="\n")
        w.writerow(["instance", "type", "field", "trial", "runs", "params"])
        for i in d["instances"]:
            w.writerow(
                [
                    i["instance"],
                    i["type"],
                    i["field"],
                    i["trial"],
                    ",".join(i["runs"]),
                    json.dumps({"offset": i["offset"], "f1_shift": i["f1_shift"]}),
                ]
            )
    reasons = sorted(
        {k for r in d["trail"] for k in r}
        - {"run", "harness", "type", "field", "trials", "carrier_fit", "role"}
    )
    with open(a.out / "eligibility.tsv", "w") as f:
        cols = [
            "run",
            "harness",
            "type",
            "field",
            "trials",
            *reasons,
            "carrier_fit",
            "role",
        ]
        w = csv.DictWriter(
            f, fieldnames=cols, delimiter="\t", lineterminator="\n", restval=0
        )
        w.writeheader()
        w.writerows(d["trail"])
    (tr / "orders.json").write_text(
        json.dumps({"orders": d["orders"], "clean": d["clean"]}, indent=2)
    )
    (tr / "per_run.json").write_text(
        json.dumps({r: [i["instance"] for i in v] for r, v in by_run.items()}, indent=2)
    )
    (a.out / "LABEL.txt").write_text(f"{a.label}\nseed {a.seed}\n")
    files = sorted(
        x for x in a.out.rglob("*") if x.is_file() and x.name != "manifest.sha256"
    )
    (a.out / "manifest.sha256").write_text(
        "".join(
            f"{hashlib.sha256(x.read_bytes()).hexdigest()}  {x.relative_to(a.out)}\n"
            for x in files
        )
    )
    print(a.out, len(d["instances"]), "instances", len(d["runs"]), "runs")


if __name__ == "__main__":
    main()
