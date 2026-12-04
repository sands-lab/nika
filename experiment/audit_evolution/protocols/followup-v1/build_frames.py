"""Build Part A frames, seeded samples, blinded sheets and the private arm key.

Reads only a sealed scoring snapshot (AUDIT_EVO_FROZEN) and the trial files of the
runs it covers. Writes four separate areas to a staging directory:

  reviewer/      the only reviewer-facing view: sheets/{evidence,candidates,records},
                 evidence_files/<anonymous trial>/ (complete current-run files of up to
                 3 seeded trials per (run, reference), the same rule for every tier),
                 and empty label tables; no arm, order, score, verdict or path
  analysis/      frames, seeded samples with weights, checks.json, and every quoted-
                 content term hit with its context for case-by-case review
  supplements/   signature locators for natural references: an independent aid, not
                 evidence, kept out of the reviewer view
  private/       unblinding.tsv (sheet and anonymous id -> arm, order, original ids,
                 judge verdict, credit), mode 700

Each area has its own manifest.sha256. Nothing is sent anywhere. See PROTOCOL.md
(Part A) and SCHEMA.md.

Usage: AUDIT_EVO_FROZEN=<v3> build_frames.py <staging dir> --prefix 0=11 1=9 2=7
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import re
import shutil
import sys
from collections import defaultdict
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
os.environ.setdefault("AUDIT_EVO_MODEL", "deepseek-v4-flash")
import common as C  # noqa: E402
import score  # noqa: E402
import score_gated as G  # noqa: E402
from eval_strata import BENCH, tiers  # noqa: E402

SEED = 20261117
PROD_KB = Path(os.environ.get("NIKA_CHECKOUT", Path(__file__).resolve().parents[4])) / "src/nika/audit/kb_data/issues"
# Units examined while developing the scorer (PROTOCOL.md): never sampled.
DEV_RUNS = {"20261010_claude_code_qwen3_8_27b_fp8"}  # order 3 step 7 of v2/v3
DEV_UNITS = {("20261014_react_qwen3_5_27b", "SIG-TSHARK-MISSING")}  # B1 cache race
OPP_SIZES = {
    ("first", "disagree"): None,
    ("first", "neither"): 40,
    ("first", "both"): 15,
    ("repeat", "disagree"): 60,
    ("repeat", "neither"): 40,
    ("repeat", "both"): 20,
}
RECORDS_PER_CELL = 30
# One evidence rule for every tier: up to this many of the reference's trials in the
# run (seeded draw), each with all of its current-run files, untruncated.
EVIDENCE_TRIALS = 3
EVIDENCE_FILES = (
    "messages.jsonl",
    "run.json",
    "ground_truth.json",
    "submission.json",
    "eval_metrics.json",
    "nika.jsonl",
)
# Words that would reveal an arm, its memory, or a score on a sheet.
LEAK = re.compile(
    r"\b(ours2?|b1|b2|b3|baseline|memory arm|lessons?\.md|knowledge base before|"
    r"seed|order|judged|verdict|same defect|different defect|credited|score[ds]?|"
    r"undecided|deepseek|qwen3\.8|claude code)\b|/workspace|/home/|runs/|results/|frozen/",
    re.I,
)


def sid(*parts) -> str:
    return hashlib.sha256(json.dumps([SEED, *parts]).encode()).hexdigest()[:12]


def write_tsv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        w = csv.DictWriter(
            f, fieldnames=list(rows[0]), delimiter="\t", lineterminator="\n"
        )
        w.writeheader()
        w.writerows(rows)


def verdict(d: dict, gid: str, g: dict) -> bool:
    return G.cached_verdict(d, gid, g)


def step_dir(arm: str, seed: int, run: str) -> Path:
    return next((C.RUNS / BENCH / arm / f"s{seed}").glob(f"[0-9][0-9]_{run}"))


def detections(arm: str, seed: int, run: str, truth: dict) -> list[dict]:
    """Strict detections of one arm step, with current trials, credit and judged pairs."""
    step = step_dir(arm, seed, run)
    dets = G.gated_detections(step, arm, G.run_trials(BENCH, run))
    credits = dict(
        (id(d), g) for d, g in G.credit(dets, "current", run, truth, verdict)
    )
    out = []
    for d in dets:
        if not d["current"]:
            continue
        pairs = [
            (gid, verdict(d, gid, truth[gid]))
            for gid, _ in score.candidates({**d, "trials": d["current"]}, run, truth)
        ]
        out.append({**d, "credit": credits.get(id(d)), "pairs": pairs})
    return out


def excerpt(run: str, trial: str, gid: str, truth: dict) -> str:
    """For a natural reference, the first text its production signature matches."""
    f = PROD_KB / f"{gid}.yaml"
    msgs = C.benchmark_dir(BENCH) / run / "trials" / trial / "messages.jsonl"
    if not f.exists() or not msgs.exists():
        return ""
    text = msgs.read_text(errors="replace")
    for s in yaml.safe_load(f.read_text()).get("detect") or []:
        pat = s.get("pattern")
        if not pat:
            continue
        try:
            m = re.search(pat, text)
        except re.error:
            continue
        if m:
            a, b = max(0, m.start() - 150), min(len(text), m.end() + 150)
            return text[a:b].replace("\n", " ")
    return ""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--prefix", nargs="+", required=True)
    a = ap.parse_args()
    if not C.FROZEN:
        sys.exit("set AUDIT_EVO_FROZEN to the sealed snapshot")
    out = a.out
    if out.exists():
        sys.exit(f"{out} exists")
    prefix = {int(x.split("=")[0]): int(x.split("=")[1]) for x in a.prefix}
    truth = score.load_truth(BENCH)
    tier = tiers(truth)
    occ = list(
        csv.DictReader(
            open(C.RESULTS / BENCH / "eval" / "prefix-gated" / "gated_occurrences.tsv"),
            delimiter="\t",
        )
    )
    runs_of = defaultdict(list)
    for r in occ:
        if (
            int(r["step"]) < prefix[int(r["order"])]
            and r["run"] not in runs_of[r["order"]]
        ):
            runs_of[r["order"]].append(r["run"])

    # ---- opportunity frame
    opp = []
    for r in occ:
        if int(r["step"]) >= prefix[int(r["order"])]:
            continue
        h2, hb = int(r["ours2"]), int(r["b1"])
        pattern = {
            (1, 1): "both",
            (1, 0): "ours2_only",
            (0, 1): "b1_only",
            (0, 0): "neither",
        }[(h2, hb)]
        dev = int(r["run"] in DEV_RUNS or (r["run"], r["defect"]) in DEV_UNITS)
        opp.append(
            {
                "order": r["order"],
                "step": r["step"],
                "run": r["run"],
                "reference": r["defect"],
                "tier": r["tier"],
                "occurrence": r["occurrence"],
                "hit_ours2": h2,
                "hit_b1": hb,
                "pattern": pattern,
                "unit": f"{r['run']}|{r['defect']}",
                "development_case": dev,
            }
        )
    out.mkdir(parents=True)
    ana, rev = out / "analysis", out / "reviewer"
    write_tsv(ana / "frames" / "opportunities.tsv", opp)

    # ---- record frame (strict detections with current-run evidence)
    det_cache: dict[tuple, list[dict]] = {}

    def dets(arm: str, order: int, run: str) -> list[dict]:
        key = (arm, order if arm == "ours2" else 0, run)
        if key not in det_cache:
            det_cache[key] = detections(arm, key[1], run, truth)
        return det_cache[key]

    recs = []
    seen_b1 = set()
    for order, runs in runs_of.items():
        for i, run in enumerate(runs):
            for arm in ("ours2", "b1"):
                if arm == "b1" and run in seen_b1:
                    continue
                for d in dets(arm, int(order), run):
                    recs.append(
                        {
                            "arm": arm,
                            "order": order if arm == "ours2" else "",
                            "step": i if arm == "ours2" else "",
                            "run": run,
                            "record": d["id"],
                            "record_class": d["class"],
                            "status": "credited" if d["credit"] else "unmatched",
                            "reference": d["credit"] or "",
                            "current_trials": len(d["current"]),
                            "development_case": int(run in DEV_RUNS),
                        }
                    )
            seen_b1.add(run)
    write_tsv(ana / "frames" / "records.tsv", recs)

    # ---- seeded samples
    rng = random.Random(SEED)
    samples, frame_counts = [], {}
    for (occurrence, group), size in OPP_SIZES.items():
        pats = {"disagree": ("ours2_only", "b1_only")}.get(group, (group,))
        frame = [
            r
            for r in opp
            if r["occurrence"] == occurrence
            and r["pattern"] in pats
            and not r["development_case"]
        ]
        take = frame if size is None or len(frame) <= size else rng.sample(frame, size)
        name = f"{occurrence}:{group}"
        frame_counts[name] = {
            "frame_n": len(frame),
            "sample_n": len(take),
            "units_in_frame": len({r["unit"] for r in frame}),
            "units_sampled": len({r["unit"] for r in take}),
        }
        for r in sorted(
            take, key=lambda r: (r["order"], int(r["step"]), r["reference"])
        ):
            samples.append(
                {
                    **r,
                    "stratum": name,
                    "frame_n": len(frame),
                    "sample_n": len(take),
                    "weight": round(len(frame) / len(take), 6) if take else "",
                    "cluster": r["unit"],
                    "seed": SEED,
                    "evidence_sheet": sid("evidence", r["unit"]),
                    "candidate_sheets": ",".join(
                        sid("candidate", r["order"], r["unit"], arm)
                        for arm in ("ours2", "b1")
                    ),
                }
            )
    write_tsv(ana / "frames" / "samples_opportunities.tsv", samples)

    rsamples, rcounts = [], {}
    for arm in ("ours2", "b1"):
        for status in ("credited", "unmatched"):
            frame = [
                r
                for r in recs
                if r["arm"] == arm
                and r["status"] == status
                and not r["development_case"]
            ]
            by_class = defaultdict(list)
            for r in frame:
                by_class[r["record_class"]].append(r)
            n = min(RECORDS_PER_CELL, len(frame))
            alloc = {
                c: max(2, round(n * len(v) / len(frame))) if frame else 0
                for c, v in by_class.items()
            }
            take = []
            for c, rows in sorted(by_class.items()):
                k = min(len(rows), alloc[c])
                take += rows if k >= len(rows) else rng.sample(rows, k)
                rcounts[f"{arm}:{status}:{c}"] = {"frame_n": len(rows), "sample_n": k}
            for r in take:
                cell = rcounts[f"{arm}:{status}:{r['record_class']}"]
                rsamples.append(
                    {
                        **r,
                        "stratum": f"{arm}:{status}:{r['record_class']}",
                        "frame_n": cell["frame_n"],
                        "sample_n": cell["sample_n"],
                        "weight": round(cell["frame_n"] / cell["sample_n"], 6),
                        "cluster": r["run"],
                        "seed": SEED,
                        "record_sheet": sid(
                            "record", arm, r["order"], r["run"], r["record"]
                        ),
                    }
                )
    write_tsv(ana / "frames" / "samples_records.tsv", rsamples)

    # ---- sheets and private key
    key_rows, leaks = [], []
    sheets = rev / "sheets"

    content_hits = []
    arm_terms = re.compile(
        r"\b(ours2?|b1|b2|b3|baseline|memory arm|lessons?\.md|knowledge base before)\b",
        re.I,
    )

    def put(kind: str, name: str, text: str, contents: list[str]) -> None:
        """Write a sheet; scan the builder's own text and the quoted content apart.

        A hit in the builder's text is a leak. A hit inside quoted record, reference
        or run text is listed with its context for review: it may be legitimate."""
        p = sheets / kind / f"{name}.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        template = text
        for c in sorted(set(contents), key=len, reverse=True):
            template = template.replace(c, " ")
        for m in LEAK.finditer(template):
            leaks.append(
                {"sheet": f"{kind}/{name}", "term": m.group(0), "in": "template"}
            )
        for c in set(contents):
            for m in LEAK.finditer(c):
                a, b = max(0, m.start() - 60), m.end() + 60
                content_hits.append(
                    {
                        "sheet": f"{kind}/{name}",
                        "term": m.group(0),
                        "arm_term": int(bool(arm_terms.fullmatch(m.group(0)))),
                        "context": " ".join(c[a:b].split()),
                    }
                )

    def rec_text(d: dict, rid: str) -> str:
        return (
            f"- record `{rid}` ({d['class']}): {d['title']}\n"
            f"  {' '.join(str(d.get('summary', '')).split())}\n"
            f"  current-run trials: {', '.join(sorted(d['current']))}\n"
        )

    done_evidence = set()
    for s in samples:
        run, gid = s["run"], s["reference"]
        if s["evidence_sheet"] not in done_evidence:
            done_evidence.add(s["evidence_sheet"])
            g = truth[gid]
            trials = sorted(set(g["trials"].get(run, [])) & G.run_trials(BENCH, run))
            chosen = sorted(
                random.Random(sid("trials", s["unit"])).sample(
                    trials, min(EVIDENCE_TRIALS, len(trials))
                )
            )
            lines = [
                f"# Evidence sheet {s['evidence_sheet']}\n",
                f"Run: `{run}`\n",
                "The reference below is a claim to check, not evidence. Label `absent` only "
                "after reading every file listed here; otherwise `insufficient`.\n",
                f"Reference ({g['class']}): {g['title']}\n\n{' '.join(str(g.get('summary', '')).split())}\n",
                f"Evidence scope: {len(chosen)} of the {len(trials)} trials this reference "
                f"covers in this run (seeded draw); every file below is complete, not truncated.\n",
            ]
            for t in chosen:
                aid = sid("trial", run, t)
                src = C.benchmark_dir(BENCH) / run / "trials" / t
                dst = rev / "evidence_files" / aid
                dst.mkdir(parents=True, exist_ok=True)
                files = []
                for name in EVIDENCE_FILES:
                    if (src / name).exists():
                        shutil.copyfile(src / name, dst / name)
                        files.append(f"{name} ({(src / name).stat().st_size} bytes)")
                lines.append(
                    f"- trial `{aid}`: evidence_files/{aid}/ — {', '.join(files)}\n"
                )
                key_rows.append(
                    {
                        "sheet": f"evidence/{s['evidence_sheet']}",
                        "kind": "trial",
                        "anon": aid,
                        "arm": "",
                        "order": "",
                        "run": run,
                        "original": t,
                        "judge_same": "",
                    }
                )
            if tier[gid] == "natural":
                sup = [
                    f"# Signature locator for evidence sheet {s['evidence_sheet']} (supplement, not evidence)\n"
                ]
                for t in chosen:
                    ex = excerpt(run, t, gid, truth)
                    sup.append(
                        f"- trial `{sid('trial', run, t)}`: {ex[:600] if ex else '(no match)'}\n"
                    )
                q = (
                    out
                    / "supplements"
                    / "signature_locators"
                    / f"{s['evidence_sheet']}.md"
                )
                q.parent.mkdir(parents=True, exist_ok=True)
                q.write_text("\n".join(sup))
            put(
                "evidence",
                s["evidence_sheet"],
                "\n".join(lines),
                [
                    run,
                    g["title"],
                    " ".join(str(g.get("summary", "")).split()),
                    g["class"],
                ]
                + [x for x in lines if x.startswith("- trial ")],
            )
        for arm, cs in zip(("ours2", "b1"), s["candidate_sheets"].split(",")):
            order = int(s["order"])
            ds = dets(arm, order, run)
            lines = [
                f"# Candidate sheet {cs}\n",
                f"Run: `{run}`\n",
                f"Reference ({truth[gid]['class']}): {truth[gid]['title']}\n",
                "## Records with current-run evidence on this run\n",
            ]
            for d in ds:
                rid = sid("rec", arm, order, run, d["id"])
                lines.append(rec_text(d, rid))
                key_rows.append(
                    {
                        "sheet": f"candidates/{cs}",
                        "kind": "record",
                        "anon": rid,
                        "arm": arm,
                        "order": order,
                        "run": run,
                        "original": d["id"],
                        "judge_same": "",
                    }
                )
            lines.append(
                "\n## Pairs to judge: does the record describe the reference defect?\n"
            )
            for d in ds:
                for pg, same in d["pairs"]:
                    if pg != gid:
                        continue
                    pid = sid("pair", arm, order, run, d["id"], gid)
                    lines.append(
                        f"- pair `{pid}`: record `{sid('rec', arm, order, run, d['id'])}` and the reference above\n"
                    )
                    key_rows.append(
                        {
                            "sheet": f"candidates/{cs}",
                            "kind": "pair",
                            "anon": pid,
                            "arm": arm,
                            "order": order,
                            "run": run,
                            "original": f"{d['id']}|{gid}",
                            "judge_same": int(same),
                        }
                    )
            key_rows.append(
                {
                    "sheet": f"candidates/{cs}",
                    "kind": "sheet",
                    "anon": cs,
                    "arm": arm,
                    "order": order,
                    "run": run,
                    "original": gid,
                    "judge_same": "",
                }
            )
            put(
                "candidates",
                cs,
                "\n".join(lines),
                [run, truth[gid]["title"], truth[gid]["class"]]
                + [rec_text(d, sid("rec", arm, order, run, d["id"])) for d in ds],
            )
    for s in rsamples:
        arm, run = s["arm"], s["run"]
        order = int(s["order"]) if s["order"] != "" else 0
        d = next(d for d in dets(arm, order, run) if d["id"] == s["record"])
        lines = [
            f"# Record sheet {s['record_sheet']}\n",
            f"Run: `{run}`\n",
            rec_text(d, s["record_sheet"]),
        ]
        lines.append(
            "\n## Reference defects whose trials overlap this record (pick any it describes, or none)\n"
        )
        for gid, _ in d["pairs"]:
            g = truth[gid]
            rid = sid("ref", s["record_sheet"], gid)
            lines.append(
                f"- reference `{rid}` ({g['class']}): {g['title']}\n  {' '.join(str(g.get('summary', '')).split())}\n"
            )
            key_rows.append(
                {
                    "sheet": f"records/{s['record_sheet']}",
                    "kind": "reference",
                    "anon": rid,
                    "arm": arm,
                    "order": s["order"],
                    "run": run,
                    "original": gid,
                    "judge_same": "",
                }
            )
        put(
            "records",
            s["record_sheet"],
            "\n".join(lines),
            [run, rec_text(d, s["record_sheet"])]
            + [x for x in lines if x.startswith("- reference ")],
        )
        key_rows.append(
            {
                "sheet": f"records/{s['record_sheet']}",
                "kind": "sheet",
                "anon": s["record_sheet"],
                "arm": arm,
                "order": s["order"],
                "run": run,
                "original": d["id"],
                "judge_same": "",
                "credited": d["credit"] or "",
            }
        )

    label_tables = {
        "labels_evidence.tsv": [
            "sheet",
            "reviewer",
            "evidence",
            "evidence_quote",
            "scope_reviewed",
            "note",
        ],
        "labels_candidates.tsv": [
            "sheet",
            "reviewer",
            "candidate_current",
            "candidate_record",
            "note",
        ],
        "labels_pairs.tsv": ["sheet", "pair", "reviewer", "same_defect", "note"],
        "labels_records.tsv": [
            "sheet",
            "reviewer",
            "real_defect",
            "current_evidence_supports",
            "describes_references",
            "duplicate_of",
            "note",
        ],
    }
    (rev / "labels").mkdir(parents=True, exist_ok=True)
    for name, cols in label_tables.items():
        (rev / "labels" / name).write_text("\t".join(cols) + "\n")

    priv = out / "private"
    priv.mkdir(mode=0o700)
    cols = [
        "sheet",
        "kind",
        "anon",
        "arm",
        "order",
        "run",
        "original",
        "judge_same",
        "credited",
    ]
    write_tsv(
        priv / "unblinding.tsv", [{c: r.get(c, "") for c in cols} for r in key_rows]
    )
    os.chmod(priv / "unblinding.tsv", 0o600)

    for f in sheets.rglob("*"):
        for m in LEAK.finditer(f.name):
            leaks.append(
                {
                    "sheet": str(f.relative_to(rev)),
                    "term": m.group(0),
                    "in": "file name",
                }
            )
    checks = {
        "snapshot": str(C.FROZEN),
        "seed": SEED,
        "development_runs": sorted(DEV_RUNS),
        "development_units": sorted("|".join(u) for u in DEV_UNITS),
        "opportunity_frame_n": len(opp),
        "opportunity_strata": frame_counts,
        "record_frame_n": len(recs),
        "record_strata": rcounts,
        "sheets": {
            k: len(list((sheets / k).glob("*.md")))
            for k in ("evidence", "candidates", "records")
        },
        "template_blinding_hits": leaks,
        "content_term_hits": len(content_hits),
        "content_arm_term_hits": sum(h["arm_term"] for h in content_hits),
    }
    (ana / "checks.json").write_text(json.dumps(checks, indent=2))
    write_tsv(
        ana / "content_term_hits.tsv",
        content_hits or [{"sheet": "", "term": "", "arm_term": "", "context": ""}],
    )
    # One manifest per area; reviewer/ holds only sheets, evidence files and empty labels.
    for d in (rev, ana, priv, out / "supplements"):
        files = sorted(
            f for f in d.rglob("*") if f.is_file() and f.name != "manifest.sha256"
        )
        (d / "manifest.sha256").write_text(
            "".join(
                f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.relative_to(d)}\n"
                for f in files
            )
        )
    print(
        json.dumps(
            {
                k: checks[k]
                for k in (
                    "opportunity_frame_n",
                    "record_frame_n",
                    "sheets",
                    "content_term_hits",
                    "content_arm_term_hits",
                )
            }
        ),
        len(leaks),
        "blinding hits",
    )


if __name__ == "__main__":
    main()
