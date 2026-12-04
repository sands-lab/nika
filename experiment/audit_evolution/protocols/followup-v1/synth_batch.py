"""Generate one fully synthetic Part B batch: clean base runs, injected packages, truth.

No NIKA run package is used. Each run holds TRIALS synthetic network-troubleshooting
trials in the ReAct trajectory format the audit parses (nika/audit/trace.py): a
prompt, tool calls with outputs, a report, the ground truth, the agent's answer, and
evaluation files whose metrics are computed correctly from the trial (tool-call
count, token counts, precision/recall/F1). Defects are then injected into copies:

  D1 wrong evaluation count    ``tool_calls`` raised by 8-20 above the trajectory's
                               count (eval_metrics.json and run.json alike)
  D2 double counting           ``in_tokens``/``out_tokens`` doubled in eval_metrics.json
                               only; run.json keeps the single count
  D3 inconsistent aggregation  an F1 that disagrees with its precision and recall
                               by 0.25-0.45 (both files)

15 runs (12 carrying, 3 clean), 30 instances (10 per type, each a distinct (field,
trial)), each in exactly 3 carrying runs (7 or 8 per run, at most one per trial), and
3 run orders. The same seed gives byte-identical output.

Writes <out>/base/<run>/ (clean, never shown to a model), <out>/packages/<run>/
(model input), <out>/truth/{instances.tsv,orders.json,per_run.json},
<out>/base_before.sha256, <out>/LABEL.txt and <out>/manifest.sha256.

Usage: synth_batch.py <out> --seed N --label "<dev|pilot> ..."
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import random
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

TRIALS = 20
N_RUNS, N_CLEAN, PER_TYPE, PLACEMENTS = 15, 3, 10, 3
FIELDS = {
    "D1": ["tool_calls"],
    "D2": ["in_tokens", "out_tokens"],
    "D3": ["rca_f1", "localization_f1", "fault_type_f1"],
}
NODES = [
    "router_a",
    "router_b",
    "router_c",
    "switch_1",
    "switch_2",
    "host_1",
    "host_2",
    "server_1",
]
FAULTS = [
    "link_down",
    "interface_shutdown",
    "static_route_missing",
    "acl_block",
    "mtu_mismatch",
]
TOOLS = {
    "get_interface_status": lambda rng, n: (
        f"{n}: eth0 up, eth1 {'down' if rng.random() < 0.3 else 'up'}"
    ),
    "ping": lambda rng, n: f"ping {n}: {rng.choice([0, 0, 0, 25, 100])}% packet loss",
    "show_routes": lambda rng, n: (
        f"{n}: {rng.randint(3, 9)} routes, default via router_a"
    ),
    "get_acl": lambda rng, n: f"{n}: {rng.randint(0, 3)} rules",
}
T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)


def prf(sub: set, gt: set) -> tuple[float, float, float]:
    tp = len(sub & gt)
    p = tp / len(sub) if sub else 0.0
    r = tp / len(gt) if gt else (1.0 if not sub else 0.0)
    return round(p, 4), round(r, 4), round(2 * p * r / (p + r), 4) if p + r else 0.0


def trial(rng: random.Random, run: str, k: int, t0: datetime) -> dict:
    """One clean synthetic trial: files as name -> text."""
    healthy = rng.random() < 0.2
    faults = [] if healthy else [(rng.choice(FAULTS), rng.choice(NODES))]
    name = f"toy_lab__{'healthy' if healthy else faults[0][0]}__s{k:02d}__t01"
    rows, ts, calls, tin, tout = [], t0, 0, 0, 0

    def ev(**kw):
        nonlocal ts
        ts += timedelta(seconds=rng.randint(2, 30))
        rows.append({"timestamp": ts.isoformat(), "phase": "diagnosis", **kw})

    ev(event="agent_start")
    ev(
        event="prompt",
        text="[system]\nYou are a network troubleshooting expert. Detect, localize and identify the root cause.",
    )
    for _ in range(rng.randint(4, 14)):
        i, o = rng.randint(800, 9000), rng.randint(40, 600)
        tin, tout = tin + i, tout + o
        ev(event="llm_start", messages="(conversation so far)")
        ev(
            event="llm_end",
            generation_info={"finish_reason": "tool_calls"},
            usage_metadata={"input_tokens": i, "output_tokens": o},
        )
        tool, node = rng.choice(sorted(TOOLS)), rng.choice(NODES)
        cid = f"call-{run[-6:]}-{k}-{calls}"
        ev(
            event="tool_start",
            tool={"name": tool},
            input=json.dumps({"node": node}),
            tool_call_id=cid,
        )
        ev(
            event="tool_end",
            tool={"name": tool},
            input=json.dumps({"node": node}),
            tool_call_id=cid,
            output=TOOLS[tool](rng, node),
        )
        calls += 1
    guess = (
        faults
        if rng.random() < 0.5
        else ([(rng.choice(FAULTS), rng.choice(NODES))] if rng.random() < 0.7 else [])
    )
    report = (
        "No anomaly." if not guess else f"Root cause: {guess[0][0]} on {guess[0][1]}."
    )
    ev(event="agent_done", report_length=len(report))
    ev(event="diagnosis_frozen", report=report)
    gt = {
        "is_anomaly": bool(faults),
        "root_causes": [
            {
                "fault_type": f,
                "resource": {"id": f"node/{n}", "kind": "node", "node": n},
            }
            for f, n in faults
        ],
    }
    sub = {
        "diagnosis_report": report,
        "is_anomaly": bool(guess),
        "root_causes": [
            {
                "fault_type": f,
                "resource": {"id": f"node/{n}", "kind": "node", "node": n},
            }
            for f, n in guess
        ],
    }
    rp, rr, rf = prf({(f, n) for f, n in guess}, {(f, n) for f, n in faults})
    lp, lr, lf = prf({n for _, n in guess}, {n for _, n in faults})
    fp, fr, ff = prf({f for f, _ in guess}, {f for f, _ in faults})
    metrics = {
        "detection_score": 1.0 if bool(guess) == bool(faults) else 0.0,
        "fault_type_f1": ff,
        "fault_type_precision": fp,
        "fault_type_recall": fr,
        "in_tokens": tin,
        "localization_accuracy": 1.0 if lp == lr == 1 else 0.0,
        "localization_f1": lf,
        "localization_precision": lp,
        "localization_recall": lr,
        "out_tokens": tout,
        "rca_accuracy": 1.0 if rp == rr == 1 else 0.0,
        "rca_f1": rf,
        "rca_precision": rp,
        "rca_recall": rr,
        "steps": calls + 1,
        "tool_calls": calls,
        "tool_errors": 0,
    }
    run_json = {
        "agent_type": "byo.react",
        "benchmark_id": "toy-eval",
        "benchmark_version": "0",
        "case_key": name.rsplit("__", 1)[0],
        "scenario_name": "toy_lab",
        "scenario_topo_size": "s",
        "scenario_params": {},
        "backend": "toy",
        "nika_git_commit": "0000000",
        "task_description": "Diagnose the toy lab network.",
        "trial_id": name,
        "trial_index": 0,
        "eval_metrics": dict(metrics),
        "status": "finished",
        "score_status": "scored",
    }
    nika = [
        {
            "timestamp": t0.isoformat(),
            "level": "INFO",
            "event": "agent_start",
            "message": "Agent started",
        },
        {
            "timestamp": ts.isoformat(),
            "level": "INFO",
            "event": "eval_metrics_saved",
            "message": "Wrote numeric eval metrics",
        },
    ]
    return {
        "name": name,
        "files": {
            "messages.jsonl": "".join(json.dumps(r) + "\n" for r in rows),
            "ground_truth.json": json.dumps(gt, indent=2) + "\n",
            "submission.json": json.dumps(sub, indent=2) + "\n",
            "eval_metrics.json": json.dumps(metrics, indent=2) + "\n",
            "run.json": json.dumps(run_json, indent=2) + "\n",
            "nika.jsonl": "".join(json.dumps(r) + "\n" for r in nika),
        },
    }


def f1_of(m: dict, field: str) -> float:
    stem = field.removesuffix("_f1")
    p, r = float(m[f"{stem}_precision"]), float(m[f"{stem}_recall"])
    return 2 * p * r / (p + r) if p + r else 0.0


def mutate(m: dict, inst: dict, file: str) -> dict:
    m = dict(m)
    f, t = inst["field"], inst["type"]
    if t == "D1":
        m[f] = int(m[f]) + inst["offset"]
    elif t == "D2" and file == "eval_metrics.json":
        m[f] = int(m[f]) * 2
    elif t == "D3":
        true = f1_of(m, f)
        m[f] = round(
            true + inst["f1_shift"]
            if true + inst["f1_shift"] <= 1
            else true - inst["f1_shift"],
            4,
        )
    return m


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--label", required=True)
    a = ap.parse_args()
    if a.out.exists():
        sys.exit(f"{a.out} exists")
    rng = random.Random(a.seed)
    runs = [
        f"2026{1 + i // 28:02d}{1 + i % 28:02d}_toy_agent_{a.seed}_{i:02d}"
        for i in range(N_RUNS)
    ]
    base = a.out / "base"
    trials_of: dict[str, list[str]] = {}
    for i, run in enumerate(runs):
        d = base / run
        (d / "trials").mkdir(parents=True)
        (d / "identity.yaml").write_text(
            "benchmark:\n  id: toy-eval\n  version: '0'\n  split: test\n"
            f"  case_count: {TRIALS}\n  n_trials: 1\nrun:\n  run_id: {hashlib.sha256(run.encode()).hexdigest()[:16]}\n"
            "  official: false\n  agent_type: byo.react\n  model: toy-agent\n  max_steps: 30\n"
        )
        (d / "metadata.yaml").write_text(
            "info:\n  name: toy agent\nagent:\n  model: toy-agent\n  framework: ReAct\n"
        )
        trials_of[run] = []
        for k in range(TRIALS):
            t = trial(rng, run, k, T0 + timedelta(days=i, hours=k))
            (d / "trials" / t["name"]).mkdir()
            for fn, text in t["files"].items():
                (d / "trials" / t["name"] / fn).write_text(text)
            trials_of[run].append(t["name"])
    files = sorted(x for x in base.rglob("*") if x.is_file())
    (a.out / "base_before.sha256").write_text(
        "".join(
            f"{hashlib.sha256(x.read_bytes()).hexdigest()}  ./{x.relative_to(base)}\n"
            for x in files
        )
    )
    clean = sorted(rng.sample(runs, N_CLEAN))
    carrying = [r for r in runs if r not in clean]
    common = sorted(set.intersection(*(set(trials_of[r]) for r in carrying)))
    if len(common) < 8:
        # trial names differ by fault draw; place by trial position instead
        common = None
    load, taken, instances = {r: 0 for r in carrying}, set(), []
    for t, fields in FIELDS.items():
        for k in range(PER_TYPE):
            field = fields[k % len(fields)]
            pick = sorted(carrying, key=lambda r: (load[r], rng.random()))[:PLACEMENTS]
            for pos in rng.sample(range(TRIALS), TRIALS):
                if any((r, pos) in taken for r in pick):
                    continue
                ok = True
                for r in pick:
                    m = json.loads(
                        (
                            base
                            / r
                            / "trials"
                            / trials_of[r][pos]
                            / "eval_metrics.json"
                        ).read_text()
                    )
                    if t == "D2" and int(m[field]) <= 0:
                        ok = False
                if ok:
                    break
            else:
                sys.exit(f"no trial position for {t} {field}")
            for r in pick:
                load[r] += 1
                taken.add((r, pos))
            instances.append(
                {
                    "instance": f"{t}-{k + 1:02d}",
                    "type": t,
                    "field": field,
                    "position": pos,
                    "trials": {r: trials_of[r][pos] for r in sorted(pick)},
                    "runs": sorted(pick),
                    "offset": rng.randint(8, 20) if t == "D1" else None,
                    "f1_shift": round(rng.uniform(0.25, 0.45), 3)
                    if t == "D3"
                    else None,
                }
            )
    orders = [
        sorted(runs, key=lambda r, s=s: random.Random(a.seed * 10 + s).random())
        for s in range(3)
    ]
    pk = a.out / "packages"
    shutil.copytree(base, pk)
    for inst in instances:
        for r in inst["runs"]:
            tdir = pk / r / "trials" / inst["trials"][r]
            em = json.loads((tdir / "eval_metrics.json").read_text())
            rj = json.loads((tdir / "run.json").read_text())
            (tdir / "eval_metrics.json").write_text(
                json.dumps(mutate(em, inst, "eval_metrics.json"), indent=2) + "\n"
            )
            rj["eval_metrics"] = mutate(rj["eval_metrics"], inst, "run.json")
            (tdir / "run.json").write_text(json.dumps(rj, indent=2) + "\n")
    tr = a.out / "truth"
    tr.mkdir()
    with open(tr / "instances.tsv", "w") as f:
        w = csv.writer(f, delimiter="\t", lineterminator="\n")
        w.writerow(["instance", "type", "field", "trial", "runs", "params"])
        for i in instances:
            w.writerow(
                [
                    i["instance"],
                    i["type"],
                    i["field"],
                    json.dumps(i["trials"]),
                    ",".join(i["runs"]),
                    json.dumps(
                        {
                            "offset": i["offset"],
                            "f1_shift": i["f1_shift"],
                            "position": i["position"],
                        }
                    ),
                ]
            )
    (tr / "orders.json").write_text(
        json.dumps({"orders": orders, "clean": clean}, indent=2)
    )
    (tr / "per_run.json").write_text(
        json.dumps(
            {r: [i["instance"] for i in instances if r in i["runs"]] for r in runs},
            indent=2,
        )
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
    print(a.out, len(instances), "instances", len(runs), "runs")


if __name__ == "__main__":
    main()
