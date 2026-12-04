"""Stratified offline evaluation of saved replay scores at matched prefixes.

Reads the per-step scores that ``score.py`` saved for each arm and seed, and for each
order (seed) compares arms on the same runs: the first ``k`` runs of that order.
Nothing is rescored here. Writes to ``<RESULTS>/<bench>/eval/<tag>/``:

  pairs.tsv         order, step, run: the matched prefix of each order
  denominators.json ground-truth size per tier, and per order the defects whose
                    trials appear in the prefix runs ("present")
  strata.tsv        per arm, order and tier: present, covered, first-coverage step
                    counts, and recurrence (later present runs detected after the first)
  checks.json       undecided judge pairs per arm (must be 0) and the arms' run settings
  scores/           frozen copies of the score files used

Tiers: ``natural`` = production KB records whose signature fires on t01 trajectories;
``plant_scanner`` = plants that change a scan packet; ``plant_runfiles`` = plants that
only change run files outside the scan packet (planted/out_of_input.json).

Usage: eval_strata.py --tag <tag> --prefix 0=10 1=8 2=7 [--arms ours2 ours]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

os.environ.setdefault("AUDIT_EVO_ALL_PLANTS", "1")
sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as C  # noqa: E402
import score  # noqa: E402

BENCH = "nika-0.2.0-planted-t01"


TIERS = ["natural", "plant_scanner", "plant_runfiles"]


def tier_names(tier: dict[str, str]) -> list[str]:
    """The NIKA tiers, then any other source present (NetOpsBench ``scope``)."""
    return TIERS + sorted(set(tier.values()) - set(TIERS))


def tiers(truth: dict) -> dict[str, str]:
    """``natural`` for signature records, the plant tiers for plants, else the source."""
    runfiles = set(
        json.loads(
            C.dep(
                "planted/out_of_input.json", C.ROOT / "planted" / "out_of_input.json"
            ).read_text()
        )["plants"]
    )
    return {
        g: "natural"
        if v["source"] == "signature"
        else (
            ("plant_runfiles" if g in runfiles else "plant_scanner")
            if v["source"] == "planted"
            else v["source"]
        )
        for g, v in truth.items()
    }


def present_by_run(truth: dict, bench: str = BENCH) -> dict[str, set[str]]:
    """Defects whose ground-truth trials for a run include a trial of that run's input."""
    from score_gated import run_trials

    out: dict[str, set[str]] = {}
    for g, v in truth.items():
        for run, ts in v["trials"].items():
            if (C.benchmark_dir(bench) / run).exists() or C.FROZEN:
                try:
                    visible = run_trials(bench, run)
                except FileNotFoundError:
                    continue
                if set(ts) & visible:
                    out.setdefault(run, set()).add(g)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    ap.add_argument("--prefix", nargs="+", required=True, help="seed=k")
    ap.add_argument("--arms", nargs="+", default=["ours2", "ours"])
    ap.add_argument("--bench", default=BENCH)
    ap.add_argument(
        "--scores", default="", help="Subdirectory of the score files, e.g. gated."
    )
    a = ap.parse_args()
    prefix = {int(x.split("=")[0]): int(x.split("=")[1]) for x in a.prefix}
    bench = a.bench
    out = C.RESULTS / bench / "eval" / a.tag
    res = C.RESULTS / bench / a.scores
    (out / "scores").mkdir(parents=True, exist_ok=True)

    truth = score.load_truth(bench)
    tier = tiers(truth)
    present = present_by_run(truth, bench)
    names = tier_names(tier)

    files = {f"{arm}_s{s}" for arm in a.arms for s in prefix} | {"b1_s0"}
    scores = {}
    for name in sorted(files):
        shutil.copy(res / f"{name}.json", out / "scores" / f"{name}.json")
        scores[name] = json.loads((res / f"{name}.json").read_text())
    b1 = {x["run"]: set(x["detected"]) for x in scores["b1_s0"]["steps"]}

    # Matched prefixes: the first k runs of each order, as replayed by the first arm.
    pairs, denoms = (
        [],
        {
            "tiers": {t: sum(1 for g in truth if tier[g] == t) for t in names},
            "orders": {},
        },
    )
    runs_of = {}
    for s, k in prefix.items():
        steps = scores[f"{a.arms[0]}_s{s}"]["steps"][:k]
        assert len(steps) == k, f"order {s} has only {len(steps)} scored steps"
        runs_of[s] = [x["run"] for x in steps]
        for arm in a.arms[1:]:
            other = [x["run"] for x in scores[f"{arm}_s{s}"]["steps"][:k]]
            assert other == runs_of[s], f"{arm} s{s} replays a different order"
        pairs += [(s, i, r) for i, r in enumerate(runs_of[s])]
        seen = set().union(*(present.get(r, set()) for r in runs_of[s]))
        denoms["orders"][s] = {
            "k": k,
            "present": len(seen),
            **{t: sum(1 for g in seen if tier[g] == t) for t in names},
        }
    (out / "pairs.tsv").write_text(
        "order\tstep\trun\n" + "".join(f"{s}\t{i}\t{r}\n" for s, i, r in pairs)
    )
    (out / "denominators.json").write_text(json.dumps(denoms, indent=2))

    rows = [
        "arm\torder\tk\ttier\tpresent\tcovered\tfirst_steps\trecur_hit\trecur_present"
    ]
    for s, k in prefix.items():
        runs = runs_of[s]
        per_arm = {
            arm: [set(x["detected"]) for x in scores[f"{arm}_s{s}"]["steps"][:k]]
            for arm in a.arms
        }
        per_arm["b1"] = [b1[r] for r in runs]
        for arm, det in per_arm.items():
            for t in names:
                gts = [
                    g
                    for g in truth
                    if tier[g] == t and any(g in present.get(r, set()) for r in runs)
                ]
                first, hit, later = {}, 0, 0
                for g in gts:
                    steps_present = [
                        i for i, r in enumerate(runs) if g in present.get(r, set())
                    ]
                    found = [i for i in steps_present if g in det[i]]
                    if found:
                        first[g] = found[0]
                        rest = [i for i in steps_present if i > found[0]]
                        later += len(rest)
                        hit += sum(1 for i in rest if g in det[i])
                hist = {}
                for i in first.values():
                    hist[i] = hist.get(i, 0) + 1
                rows.append(
                    f"{arm}\t{s}\t{k}\t{t}\t{len(gts)}\t{len(first)}\t"
                    f"{json.dumps(dict(sorted(hist.items())))}\t{hit}\t{later}"
                )
    (out / "strata.tsv").write_text("\n".join(rows) + "\n")

    checks = {
        "undecided": {
            name: sum(x.get("undecided", 0) for x in sc["steps"])
            for name, sc in scores.items()
        },
        "settings": {},
    }
    for name in scores:
        arm, seed = name.rsplit("_s", 1)
        steps = sorted((C.RUNS / bench / arm / f"s{seed}").glob("[0-9][0-9]_*"))
        done = [
            json.loads((p / "done.json").read_text())
            for p in steps
            if (p / "done.json").exists()
        ]
        checks["settings"][name] = {
            "aliases": sorted({d.get("alias") for d in done}),
            "agent_seconds_mean": round(
                sum(d["agent"].get("seconds", 0) for d in done) / max(1, len(done))
            ),
            "agent_input_tokens_mean": round(
                sum((d["agent"].get("tokens") or {}).get("input", 0) for d in done)
                / max(1, len(done))
            ),
            "proposals_mean": round(
                sum(len(d.get("proposals") or []) for d in done) / max(1, len(done)), 1
            ),
            "steps_without_decisions": sum(
                1 for d in done if d["agent"].get("undecided")
            ),
        }
    (out / "checks.json").write_text(json.dumps(checks, indent=2))
    print(out)


if __name__ == "__main__":
    main()
