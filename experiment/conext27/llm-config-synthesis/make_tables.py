#!/usr/bin/env python3
"""Build tables/ and trials/ for the configuration synthesis package.

Reads the four source sets and writes CSVs under the package.
Trial 1 outcomes use the first evaluated round whose L1-L3 all pass, using the
public-behavior sidecar (behavior.json) when it exists. Trials 2 and 3 use
first_pass_round from replicates-supplement/trajectories.json. The script
asserts that its platform x model table equals the one in
replicates-supplement/REPORT.md.

Usage: python3 make_tables.py [SRC] [OUT]
"""
import csv
import json
import re
import statistics
import sys
from pathlib import Path

SRC = Path(sys.argv[1] if len(sys.argv) > 1 else "runs/llm-config-synthesis")
OUT = Path(sys.argv[2] if len(sys.argv) > 2 else "release/llm-config-synthesis")
PKG = "rq1-synthesis"
REP = SRC / "replicates-supplement"
MODELS = ("gpt", "opus")
MODEL_ID = {"gpt": "gpt-6.1-sol", "opus": "claude-opus-5-5", "netdojo": ""}
HARNESS = {"gpt": "codex-cli", "opus": "claude-code", "netdojo": "netdojo"}
PLATFORMS = {"routeros": "RouterOS", "nokia_srlinux": "SR Linux", "iosxr": "IOS XR", "frr": "FRR", "sonic": "SONiC"}
MAX_ROUND = 8
UNBUILT = {  # the two unbuilt IOS XR cells and where their offline records live
    "clos2-iosxr": ("fill-six-supplement", "Clos", 1),
    "isp-isis-iosxr": ("isis-supplement", "ISP", 1),
}


def load(p):
    return json.loads(Path(p).read_text())


def write(path, header, rows):
    path = OUT / path
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        for r in rows:
            w.writerow(["" if r.get(h) is None else (str(r[h]).lower() if isinstance(r[h], bool) else r[h]) for h in header])


def rounds_of(path):
    out = []
    for receipt in sorted(Path(path).glob("round-*/result.json"), key=lambda p: int(p.parent.name.split("-")[1])):
        raw = load(receipt)
        side = receipt.with_name("behavior.json")
        verdict = load(side)["public_behavior"] if side.exists() else raw
        usage = {}
        pr = receipt.with_name("provider-response.json")
        if pr.exists():
            usage = load(pr).get("usage") or {}
        out.append(dict(raw=raw, verdict=verdict, behavior=side.exists(), usage=usage, has_provider=pr.exists(), receipt=receipt))
    return out


def first_pass(rounds):
    for r in rounds:
        if r["raw"]["status"] == "evaluated" and all(r["verdict"].get(f"L{n}") == "passed" for n in (1, 2, 3)):
            return r["raw"]["round"]
    return None


def ssum(vals):
    vals = [v for v in vals if isinstance(v, (int, float))]
    return round(sum(vals), 3) if vals else None


inv = load(REP / "inventory.json")
traj = {(r["variant"], r["system"], r["trial"]): r for r in load(REP / "trajectories.json")}
t1idx = {(r["variant"], r["system"]): r for r in load(REP / "trial-1-index.json")}
extra_inv = {**load(SRC / "fill-six-supplement/inventory.json"), **load(SRC / "isis-supplement/inventory.json")}

cells = []  # 25 cells: 23 built + 2 unbuilt
for v, m in inv.items():
    cells.append(dict(variant=v, platform=m["platform"], scenario=m["scenario"], stage=m["stage"], built=True,
                      nika_revision=m["source_commit"], archive=m["archive"]))
for v, (src, scen, stage) in UNBUILT.items():
    m = extra_inv[v]
    cells.append(dict(variant=v, platform=m["platform"], scenario=scen.lower(), stage=stage, built=False,
                      nika_revision=m.get("nika_commit", ""), archive=f"{src}/{v}"))

trials, interrupted, pair_rows, round_rows = [], [], [], []


def common(cell, system, t):
    return dict(trial_key=f"{system}__{cell['variant']}__t{t:02d}", package=PKG, config_id=system,
                model=MODEL_ID[system], harness=HARNESS[system], case_key=cell["variant"], scenario=cell["scenario"],
                fault=None, vendor_or_platform=cell["platform"], size="small", trial_index=t,
                nika_revision=cell["nika_revision"], detection=None, localization_f1=None, rca_f1=None, tool_calls=None,
                cost_usd=None, stage="commercial" if cell["stage"] == 1 else "open_source", built=cell["built"])


def fill_rounds(row, rounds, member_dir, scoring):
    fp = first_pass(rounds)
    row.update(first_pass_round=fp, round_0_pass=fp == 0, final_pass=fp is not None,
               rounds_measured=len(rounds), last_round=rounds[-1]["raw"]["round"] if rounds else None,
               requests=sum(r["has_provider"] for r in rounds) or None,
               input_tokens=ssum(r["usage"].get("input_tokens") for r in rounds),
               cached_input_tokens=ssum(r["usage"].get("cached_input_tokens") for r in rounds),
               output_tokens=ssum(r["usage"].get("output_tokens") for r in rounds),
               agent_seconds=ssum(r["raw"].get("llm_wall_s") for r in rounds),
               total_wall_seconds=ssum(r["raw"].get("total_wall_s") for r in rounds),
               scoring_view=scoring, trajectory_path=member_dir)
    if rounds:
        last = rounds[-1]["verdict"]
        row.update(last_intent_passed=last.get("intent_passed", rounds[-1]["raw"].get("intent_passed")),
                   last_intent_total=last.get("intent_total", rounds[-1]["raw"].get("intent_total")))
    for r in rounds:
        raw = r["raw"]
        round_rows.append(dict(trial_key=row["trial_key"], round=raw["round"], status=raw.get("status"),
                               l1=r["verdict"].get("L1"), l2=r["verdict"].get("L2"), l3=r["verdict"].get("L3"),
                               released_l1=raw.get("L1"), released_l2=raw.get("L2"), released_l3=raw.get("L3"),
                               batfish=raw.get("batfish"), intent_passed=raw.get("intent_passed"),
                               intent_total=raw.get("intent_total"), behavior_sidecar=r["behavior"],
                               llm_wall_s=raw.get("llm_wall_s"), total_wall_s=raw.get("total_wall_s"),
                               input_tokens=r["usage"].get("input_tokens"), output_tokens=r["usage"].get("output_tokens"),
                               error=(raw.get("error") or None) and str(raw.get("error"))[:300],
                               receipt=str(r["receipt"].relative_to(SRC))))
    return fp


def add_interrupted(key, path):
    d = SRC / path / "interrupted"
    n = 0
    if d.is_dir():
        for a in sorted(d.iterdir()):
            if a.is_dir():
                n += 1
                interrupted.append(dict(trial_key=key, attempt=a.name, round=int(a.name.split("-")[1]),
                                        has_candidate=(a / "candidate.json").exists(),
                                        has_provider_response=(a / "provider-response.json").exists(),
                                        member_path=str(Path(path) / "interrupted" / a.name) + "/"))
    return n


for cell in cells:
    v = cell["variant"]
    scoring = "public_behavior" if v == "isp-isis-routeros" else "released"
    # NetDojo gate (one per variant; repetitions reuse the archived gate)
    nd = common(cell, "netdojo", 1)
    if cell["built"]:
        base = SRC / cell["archive"]
        retries = sorted((base / "baseline-retries").glob("*/result.json"),
                         key=lambda p: (load(p).get("started_at") or "", p.parent.name)) if (base / "baseline-retries").is_dir() else []
        prev = None
        for i, rp in enumerate(retries, 1):
            raw = load(rp)
            err = raw.get("error") or raw.get("runtime_error")
            if raw.get("status") == "error" and not err:
                err = "status error"
            verdict = f"L1 {raw.get('L1')}, L2 {raw.get('L2')}, L3 {raw.get('L3')}, batfish {raw.get('batfish')}"
            r = common(cell, "netdojo", 1)
            r.update(trial_key=f"netdojo__{v}__t01__attempt{i:02d}", status="infra_failed" if raw.get("status") == "error" else "agent_failed",
                     failure_class=("baseline_harness_error: " + str(err)[:200]) if raw.get("status") == "error" else ("baseline_gate_failed: " + verdict),
                     retry_of=prev, source_set=cell["archive"].split("/")[0],
                     trajectory_path=str(rp.parent.relative_to(SRC)) + "/")
            trials.append(r)
            prev = r["trial_key"]
        rounds = rounds_of(base / "netdojo")
        fp = fill_rounds(nd, rounds, f"{cell['archive']}/netdojo/", scoring)
        nd.update(status="scored", failure_class=None if fp is not None else "baseline_not_passed", retry_of=prev,
                  source_set=cell["archive"].split("/")[0])
    else:
        nd.update(status="not_run", failure_class="unbuilt_iosxr_awaiting_live_admission",
                  source_set=cell["archive"].split("/")[0], trajectory_path=f"{cell['archive']}/")
    trials.append(nd)
    for system in MODELS:
        outcome = {}
        for t in (1, 2, 3):
            r = common(cell, system, t)
            if not cell["built"]:
                r.update(status="not_run", failure_class="unbuilt_iosxr_awaiting_live_admission", retry_of=None,
                         source_set=cell["archive"].split("/")[0], trajectory_path=f"{cell['archive']}/")
                trials.append(r)
                outcome[t] = None
                continue
            if t == 1:
                arch = t1idx[(v, system)]["archive"]
                fp = fill_rounds(r, rounds_of(SRC / arch), arch + "/", scoring)
                state = "passed" if fp is not None else "budget-exhausted"
                r["source_set"] = arch.split("/")[0]
                assert fp == t1idx[(v, system)]["first_pass_round"], (v, system)
                r["interrupted_generation_attempts"] = add_interrupted(r["trial_key"], arch)
            else:
                tr = traj[(v, system, t)]
                path = f"replicates-supplement/trial-{t}/{v}/{system}"
                fp = fill_rounds(r, rounds_of(SRC / path), path + "/", scoring)
                assert fp == tr["first_pass_round"], (v, system, t, fp, tr["first_pass_round"])
                state = tr["state"]
                r["source_set"] = "replicates-supplement"
                r["interrupted_generation_attempts"] = add_interrupted(r["trial_key"], path)
            r.update(status="scored", retry_of=None, final_state=state,
                     failure_class=None if fp is not None else "budget_exhausted_round_8_no_live_pass")
            if fp is None:
                assert r["last_round"] == MAX_ROUND, (v, system, t)
            trials.append(r)
            outcome[t] = r
        fps = [outcome[t]["first_pass_round"] if outcome[t] else None for t in (1, 2, 3)]
        built = cell["built"]
        passed = [f for f in fps if f is not None]
        pair_rows.append(dict(
            variant=v, platform=cell["platform"], platform_label=PLATFORMS[cell["platform"]], scenario=cell["scenario"],
            stage="commercial" if cell["stage"] == 1 else "open_source", built=built, system=system, model=MODEL_ID[system],
            trial_1_first_pass_round=fps[0], trial_2_first_pass_round=fps[1], trial_3_first_pass_round=fps[2],
            trial_1_state=outcome[1]["final_state"] if built else "not_run",
            trial_2_state=outcome[2]["final_state"] if built else "not_run",
            trial_3_state=outcome[3]["final_state"] if built else "not_run",
            measured_trials=3 if built else 0, round_0_passes=fps.count(0) if built else None,
            final_passes=len(passed) if built else None,
            round_0_outcome_varies=(0 < fps.count(0) < 3) if built else None,
            final_outcome_varies=(0 < fps.count(None) < 3) if built else None,
            first_pass_round_varies=(len(set(passed)) > 1) if built else None,
            min_first_pass_round=min(passed) if passed else None, max_first_pass_round=max(passed) if passed else None,
            mean_first_pass_round=round(statistics.mean(passed), 3) if passed else None,
            stdev_first_pass_round=round(statistics.stdev(passed), 3) if len(passed) > 1 else None,
            scoring_view=scoring))
    pair_rows.append(dict(variant=v, platform=cell["platform"], platform_label=PLATFORMS[cell["platform"]],
                          scenario=cell["scenario"], stage="commercial" if cell["stage"] == 1 else "open_source",
                          built=cell["built"], system="netdojo", model="",
                          trial_1_first_pass_round=nd.get("first_pass_round"),
                          trial_1_state=("passed" if nd.get("first_pass_round") is not None else "failed") if cell["built"] else "not_run",
                          trial_2_state="reuses_trial_1_gate" if cell["built"] else "not_run",
                          trial_3_state="reuses_trial_1_gate" if cell["built"] else "not_run",
                          measured_trials=1 if cell["built"] else 0, scoring_view=scoring))

# trials.csv
COMMON = "trial_key, package, config_id, model, harness, case_key, scenario, fault, vendor_or_platform, size, trial_index, nika_revision, status, failure_class, retry_of, detection, localization_f1, rca_f1, requests, tool_calls, input_tokens, output_tokens, agent_seconds, cost_usd, trajectory_path".split(", ")
EXTRA = ["source_set", "stage", "built", "final_state", "first_pass_round", "round_0_pass", "final_pass", "rounds_measured",
         "last_round", "last_intent_passed", "last_intent_total", "cached_input_tokens", "total_wall_seconds",
         "interrupted_generation_attempts", "scoring_view"]
write("trials/trials.csv", COMMON + EXTRA, trials)
write("trials/rounds.csv", list(round_rows[0]), round_rows)
write("trials/interrupted-generations.csv", list(interrupted[0]), interrupted)

# tables
PH = list(pair_rows[0])
write("tables/matrix-25-cells-3-trials.csv", PH, pair_rows)

model_pairs = [p for p in pair_rows if p["system"] in MODELS]
plat_rows = []
for plat, label in PLATFORMS.items():
    for system in MODELS:
        ps = [p for p in model_pairs if p["platform"] == plat and p["system"] == system]
        built = [p for p in ps if p["built"]]
        row = dict(platform=plat, platform_label=label, system=system, model=MODEL_ID[system],
                   built_variants=len(built), unbuilt_variants=len(ps) - len(built))
        allf = []
        for t in (1, 2, 3):
            f = [p[f"trial_{t}_first_pass_round"] for p in built]
            allf += f
            row[f"trial_{t}_final_pass"] = sum(x is not None for x in f)
            row[f"trial_{t}_round_0_pass"] = f.count(0)
            row[f"trial_{t}_measured"] = len(f)
        row.update(all_trials_round_0_pass=allf.count(0), all_trials_final_pass=sum(x is not None for x in allf),
                   all_trials_measured=len(allf))
        plat_rows.append(row)
write("tables/platform-model-3-trial-summary.csv", list(plat_rows[0]), plat_rows)

# check against replicates-supplement/REPORT.md
rep = (REP / "REPORT.md").read_text()
for row in plat_rows:
    m = re.search(rf"^\| {re.escape(row['platform_label'])} \| {row['system']} \| (.+) \|$", rep, re.M)
    got = [c.strip() for c in m.group(1).split("|")]
    mine = [f"{row[f'trial_{t}_final_pass']}/{row[f'trial_{t}_measured']}" for t in (1, 2, 3)] + [
        f"{row['all_trials_round_0_pass']}/{row['all_trials_measured']}", f"{row['all_trials_final_pass']}/{row['all_trials_measured']}"]
    assert got == mine, (row["platform_label"], row["system"], got, mine)

conv = []
for plat in list(PLATFORMS) + ["all"]:
    for system in MODELS:
        ps = [p for p in model_pairs if p["built"] and p["system"] == system and plat in ("all", p["platform"])]
        for trial in ("1", "2", "3", "all"):
            f = [p[f"trial_{t}_first_pass_round"] for p in ps for t in ((1, 2, 3) if trial == "all" else (int(trial),))]
            for rnd in range(MAX_ROUND + 1):
                k = sum(x is not None and x <= rnd for x in f)
                conv.append(dict(platform=plat, platform_label=PLATFORMS.get(plat, "All platforms"), system=system,
                                 model=MODEL_ID[system], trial=trial, round=rnd, measured_runs=len(f),
                                 cumulative_passes=k, cumulative_pass_pct=round(100 * k / len(f), 2)))
write("tables/convergence-platform-model-3-trial.csv", list(conv[0]), conv)

var = []
for stage in ("commercial", "open_source", "all"):
    for system in MODELS + ("all",):
        ps = [p for p in model_pairs if p["built"] and stage in ("all", p["stage"]) and system in ("all", p["system"])]
        passed = [p for p in ps if p["final_passes"]]
        var.append(dict(stage=stage, system=system, triplicates=len(ps),
                        round_0_outcome_varies=sum(p["round_0_outcome_varies"] for p in ps),
                        final_outcome_varies=sum(p["final_outcome_varies"] for p in ps),
                        first_pass_round_varies=sum(p["first_pass_round_varies"] for p in ps),
                        all_three_round_0_pass=sum(p["round_0_passes"] == 3 for p in ps),
                        all_three_final_pass=sum(p["final_passes"] == 3 for p in ps),
                        no_final_pass=sum(p["final_passes"] == 0 for p in ps),
                        median_first_pass_round_range=statistics.median(
                            [p["max_first_pass_round"] - p["min_first_pass_round"] for p in passed]) if passed else None,
                        max_first_pass_round_range=max(
                            [p["max_first_pass_round"] - p["min_first_pass_round"] for p in passed]) if passed else None))
write("tables/variation-3-trial.csv", list(var[0]), var)
# check stage rows against REPORT.md
for label, stage in (("Commercial", "commercial"), ("Open-source", "open_source")):
    m = re.search(rf"^\| {label} \| (\d+) \| (\d+) \| (\d+) \| (\d+) \|$", rep, re.M)
    row = next(r for r in var if r["stage"] == stage and r["system"] == "all")
    assert [int(x) for x in m.groups()] == [row["triplicates"], row["round_0_outcome_varies"],
                                            row["final_outcome_varies"], row["first_pass_round_varies"]], label

# original 32-variant tables: verbatim copies of REPORT.md tables (no recomputation)
def md_tables(text):
    heads, out, cur = [], [], None
    for line in text.splitlines():
        h = re.match(r"^(#+) (.*)", line)
        if h:
            heads = heads[: len(h.group(1)) - 1] + [h.group(2)]
            cur = None
            continue
        if line.startswith("|"):
            cells_ = [re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", c.strip()).replace("`", "") for c in line.strip().strip("|").split("|")]
            if cur is None:
                cur = dict(section=" / ".join(heads[1:]), header=cells_, rows=[])
                out.append(cur)
            elif not set("".join(cells_)) <= set("-: "):
                cur["rows"].append(cells_)
        else:
            cur = None
    return out


def snake(s):
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


orig = []
# The trajectory archive lacks the top-level REPORT.md; the package keeps it as
# provenance/reports/full-REPORT.md next to code/.
TOP_REPORT = SRC / "REPORT.md"
if not TOP_REPORT.is_file():
    TOP_REPORT = Path(__file__).resolve().parent.parent / "provenance" / "reports" / "full-REPORT.md"
for tb in md_tables(TOP_REPORT.read_text()):
    sec = tb["section"]
    if not (sec.startswith(("Live outcomes", "Verification layers", "Outcomes by"))):
        continue
    for r in tb["rows"]:
        d = dict(section=sec)
        d.update({snake(h): c for h, c in zip(tb["header"], r)})
        orig.append(d)
hdr = []
for d in orig:
    hdr += [k for k in d if k not in hdr]
write("tables/original-32/report-outcome-tables.csv", hdr, orig)

full = load(SRC / "full/trajectories.json")
pairs32 = []
for r in full:
    rounds = rounds_of(SRC / "full" / r["variant"] / r["system"])
    fp = first_pass(rounds)
    pairs32.append(dict(variant=r["variant"], system=r["system"], model=MODEL_ID[r["system"]], block=r.get("block"),
                        platform=r["platform"], scale=r["scale"], protocol=r.get("protocol"), nodes=r.get("nodes"),
                        routers=r.get("routers"), state=r["state"], first_pass_round=fp, round_0_pass=fp == 0,
                        final_pass=fp is not None, rounds_measured=len(rounds)))
write("tables/original-32/pair-outcomes.csv", list(pairs32[0]), pairs32)
summ = {s: dict(system=s, pairs=0, round_0_pass=0, final_pass=0) for s in ("netdojo", "opus", "gpt")}
for p in pairs32:
    summ[p["system"]]["pairs"] += 1
    summ[p["system"]]["round_0_pass"] += p["round_0_pass"]
    summ[p["system"]]["final_pass"] += p["final_pass"]
write("tables/original-32/summary-by-system.csv", ["system", "pairs", "round_0_pass", "final_pass"], summ.values())
# cross-check against REPORT "Live outcomes"
lo = {d["system"]: d for d in orig if d["section"] == "Live outcomes"}
for s, lbl in (("netdojo", "NetDojo"), ("opus", "Claude Opus 5.5"), ("gpt", "GPT-6.1-sol")):
    assert lo[lbl]["round_0_pass"] == f"{summ[s]['round_0_pass']}/{summ[s]['pairs']}", (s, lo[lbl])
    assert lo[lbl]["final_pass"] == f"{summ[s]['final_pass']}/{summ[s]['pairs']}", (s, lo[lbl])
print(f"trials={len(trials)} rounds={len(round_rows)} interrupted={len(interrupted)} pairs={len(pair_rows)} orig_pairs={len(pairs32)}")
