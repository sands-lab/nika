"""Evidence-gated scoring: a detection counts only through trials this run's audit cites.

``score.py`` takes a record's trials from its provenance refs. Trial names do not
include the run, so a record carried over from an earlier run overlaps the same tasks
in every later run and is credited there without any evidence from that run. This
scorer filters each record's trials by source *before* candidates are built, then runs
the same candidate rule, cached judge verdicts, and maximum one-to-one matching.

Per record and trial, against the knowledge base the step started from (the previous
step's accepted KB for memory arms, the built-in KB otherwise):

  current     an audit-final hit naming the record (known issue or lead) on this
              run; a provenance ref (full trial:step string) absent
              from the starting KB (written in this step by the pipeline or the
              agent); a ref of a proposal written in this step, kept or merged
  unattributed  a ref already in the starting KB, on a record the agent rewrote in
              this step: it may have been re-checked in this run or merely kept
  historical  a ref already in the starting KB, on a record left unchanged

Only ``current`` trials that exist in this run's input count for the main score;
``unattributed`` trials are added only in a separate relaxed score; re-matching
with more candidates can swap credited defects, so it is not a strict upper bound. Trials outside this run's input are
counted as ``outside``. B3 findings cite this run only and are all current.

Usage: score_gated.py --arm ARM --seed N [--bench B] [--out DIR]
       score_gated.py --selftest
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as C  # noqa: E402
import score  # noqa: E402

MEMORY = C.MEMORY_ARMS


def _issues(kb: Path) -> dict[str, dict]:
    out = {}
    for f in (kb / "issues").glob("*.yaml"):
        d = yaml.safe_load(f.read_text())
        out[d["id"]] = d
    return out


def _refs(d: dict | None) -> set[str]:
    """Full provenance refs (``trial:step``), compared before projecting to trials."""
    if not d:
        return set()
    return {str(r) for r in (d.get("provenance") or {}).get("refs") or []}


def _trials(refs: set[str]) -> set[str]:
    return {r.split(":")[0] for r in refs}


def start_kb(step: Path, arm: str) -> Path:
    done = json.loads((step / "done.json").read_text())
    if arm in MEMORY and done["index"]:
        prev = sorted(step.parent.glob(f"{done['index'] - 1:02d}_*"))[0]
        return prev / "review" / "kb"
    return C.dep("empty_kb", C.EMPTY_KB)


def gated_detections(
    step: Path, arm: str, run_trials: set[str], kb_start: Path | None = None
) -> list[dict]:
    """``score.detections`` with each record's trials split by source."""
    dets = score.detections(step, arm)
    if arm == "b3":
        for d in dets:
            d["current"] = d["trials"] & run_trials
            d["unattributed"] = set()
            d["outside"] = d["trials"] - run_trials
        return dets
    base = _issues(kb_start or start_kb(step, arm))
    final = _issues(step / "review" / "kb")
    pipeline = _issues(step / "kb.pipeline")
    # Same hits as score.detections: known issues and leads that name a record.
    hits: dict[str, set[str]] = {}
    audit = step / "audit-final.json"
    if audit.exists():
        report = json.loads(audit.read_text())
        for h in report["known_issues"] + report["leads"]:
            hits.setdefault(h["id"], set()).update(h["trials"])
    for d in dets:
        rec = final.get(d["id"]) or pipeline.get(d["id"])
        refs = _refs(rec)
        old = _refs(base.get(d["id"]))
        changed = d["id"] not in base or rec != base[d["id"]]
        # A ref string absent from the starting KB was written in this step; its
        # trial counts even if another step of the same trial was cited before.
        cur = _trials(refs - old) | hits.get(d["id"], set())
        unattr = _trials(refs & old) - cur if changed else set()
        d["current"] = cur & run_trials
        d["unattributed"] = unattr & run_trials
        d["outside"] = (cur | unattr) - run_trials
    return dets


def run_trials(bench: str, run: str) -> set[str]:
    if C.FROZEN:
        return set(
            json.loads((C.FROZEN / "trials" / bench / f"{run}.json").read_text())
        )
    return {p.name for p in (C.benchmark_dir(bench) / run / "trials").iterdir()}


def credit(dets: list[dict], use: str, run: str, truth: dict, verdict) -> list:
    """The same candidate rule and one-to-one matching as score.py, on gated trials."""
    ds = []
    for d in dets:
        trials = d["current"] | (d["unattributed"] if use == "relaxed" else set())
        ds.append((d, score.candidates({**d, "trials": trials}, run, truth)))
    same = [
        [
            g
            for ov, g in sorted(((ov, g) for g, ov in cs), reverse=True)
            if verdict(d, g, truth[g])
        ]
        for d, cs in ds
    ]
    return list(zip([d for d, _ in ds], score.match(same)))


def cached_verdict(d: dict, gid: str, g: dict) -> bool:
    k = score._pair_key(d, gid, g)
    score.log_key(k)
    f = score.JUDGE_CACHE / k[:2] / f"{k}.json"
    if not f.exists():
        raise RuntimeError(f"judge cache has no verdict for {d['id']} / {gid}")
    return bool(json.loads(f.read_text())["same"])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bench", default="nika-0.2.0-planted-t01")
    ap.add_argument("--arm")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        selftest()
        return
    truth = score.load_truth(a.bench)
    out_dir = a.out or C.RESULTS / a.bench / "gated"
    out_dir.mkdir(parents=True, exist_ok=True)
    steps = sorted((C.RUNS / a.bench / a.arm / f"s{a.seed}").glob("[0-9][0-9]_*"))
    rows, cum, cum_up = [], set(), set()
    for step in steps:
        if not (step / "done.json").exists():
            break
        run = step.name[3:]
        trials = run_trials(a.bench, run)
        dets = gated_detections(step, a.arm, trials)
        main_ = {g for _, g in credit(dets, "current", run, truth, cached_verdict) if g}
        relaxed = {
            g for _, g in credit(dets, "relaxed", run, truth, cached_verdict) if g
        }
        cum |= main_
        cum_up |= relaxed
        rows.append(
            {
                "step": step.name,
                "run": run,
                "detected": sorted(main_),
                "detected_relaxed": sorted(relaxed),
                # Re-matching with more candidate edges can trade a credited defect
                # for another: the relaxed credits are not a superset of the strict ones.
                "relaxed_dropped": sorted(main_ - relaxed),
                "cumulative": len(cum),
                "cumulative_relaxed": len(cum_up),
                "trial_sources": {
                    k: sum(len(d[k]) for d in dets)
                    for k in ("current", "unattributed", "outside")
                },
            }
        )
    res = {
        "bench": a.bench,
        "arm": a.arm,
        "seed": a.seed,
        "truth": len(truth),
        "rule": "evidence-gated (score_gated.py)",
        "steps": rows,
        "detected": sorted(cum),
        "detected_relaxed": sorted(cum_up),
    }
    C.write_json(out_dir / f"{a.arm}_s{a.seed}.json", res)
    print(
        a.arm, a.seed, len(rows), "steps", len(cum), "detected", len(cum_up), "relaxed"
    )


def selftest() -> None:
    """Two runs A and B share trial name T. A cites T; B carries the record unchanged.

    Every case runs for each memory arm, so a new memory arm cannot reintroduce
    credit for records carried over without current-run evidence."""
    for arm in sorted(MEMORY):
        _selftest(arm)
        print("selftest passed:", arm)


def _selftest(arm: str) -> None:
    truth = {
        "G": {
            "class": "harness_defect",
            "title": "t",
            "summary": "s",
            "source": "signature",
            "trials": {"runA": ["T__t01"], "runB": ["T__t01"]},
        }
    }
    rec = {
        "id": "R",
        "class": "harness_defect",
        "title": "t",
        "summary": "s",
        "detect": [],
        "provenance": {"refs": ["T__t01:3"]},
    }

    def kb(root: Path, issues: list[dict]) -> Path:
        (root / "issues").mkdir(parents=True)
        for d in issues:
            (root / "issues" / f"{d['id']}.yaml").write_text(yaml.safe_dump(d))
        return root

    def step(root: Path, index: int, final: list[dict], hits: list[str]) -> Path:
        kb(root / "review" / "kb", final)
        kb(root / "kb.pipeline", final)
        (root / "done.json").write_text(
            json.dumps({"arm": arm, "index": index, "proposals": []})
        )
        (root / "verify.json").write_text("[]")
        (root / "audit-final.json").write_text(
            json.dumps(
                {
                    "known_issues": [{"id": "R", "trials": hits}] if hits else [],
                    "leads": [],
                }
            )
        )
        return root

    def same(d, gid, g):
        return True

    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        empty = kb(t / "empty", [])
        a = step(t / "s" / "00_runA", 0, [rec], [])
        dets = gated_detections(a, arm, {"T__t01"}, kb_start=empty)
        assert [g for _, g in credit(dets, "current", "runA", truth, same)] == ["G"]
        # B: the record is carried unchanged and nothing in run B cites T.
        b = step(t / "s" / "01_runB", 1, [rec], [])
        dets = gated_detections(b, arm, {"T__t01"}, kb_start=a / "review" / "kb")
        assert [g for _, g in credit(dets, "current", "runB", truth, same)] == [None]
        assert [g for _, g in credit(dets, "relaxed", "runB", truth, same)] == [None]
        # B': the record's signature fires on run B's T: current evidence.
        shutil.copytree(a, t / "s2" / a.name)
        b2 = step(t / "s2" / "01_runB", 1, [rec], ["T__t01"])
        dets = gated_detections(b2, arm, {"T__t01"}, kb_start=a / "review" / "kb")
        assert [g for _, g in credit(dets, "current", "runB", truth, same)] == ["G"]
        # B'': the agent rewrote the record but kept the old ref: unattributed only.
        rewritten = {**rec, "summary": "s, seen again"}
        shutil.copytree(a, t / "s3" / a.name)
        b3 = step(t / "s3" / "01_runB", 1, [rewritten], [])
        dets = gated_detections(b3, arm, {"T__t01"}, kb_start=a / "review" / "kb")
        assert [g for _, g in credit(dets, "current", "runB", truth, same)] == [None]
        assert [g for _, g in credit(dets, "relaxed", "runB", truth, same)] == ["G"]
        # B4: the record had T:3; the agent adds T:9 in run B. The new ref string is
        # current; it shows only that the ref was written in this step.
        cited = {**rec, "provenance": {"refs": ["T__t01:3", "T__t01:9"]}}
        shutil.copytree(a, t / "s4" / a.name)
        b4 = step(t / "s4" / "01_runB", 1, [cited], [])
        dets = gated_detections(b4, arm, {"T__t01"}, kb_start=a / "review" / "kb")
        assert [g for _, g in credit(dets, "current", "runB", truth, same)] == ["G"]
        # Same trial name and step in both runs. B5: run B confirms T:3 again and writes
        # the identical ref into a rewritten record; the string equals the inherited
        # one, so it is not current evidence (unattributed only), the same as an
        # unchanged carry-over (B). B6: the same confirmation reaches current credit
        # through run B's own signature hit, without any new step string.
        confirmed = {
            **rec,
            "summary": "s, confirmed in run B",
            "evidence": ["T__t01:3 x"],
        }
        shutil.copytree(a, t / "s5" / a.name)
        b5 = step(t / "s5" / "01_runB", 1, [confirmed], [])
        dets = gated_detections(b5, arm, {"T__t01"}, kb_start=a / "review" / "kb")
        assert dets[0]["current"] == set() and dets[0]["unattributed"] == {"T__t01"}
        assert [g for _, g in credit(dets, "current", "runB", truth, same)] == [None]
        shutil.copytree(a, t / "s6" / a.name)
        b6 = step(t / "s6" / "01_runB", 1, [rec], ["T__t01"])
        dets = gated_detections(b6, arm, {"T__t01"}, kb_start=a / "review" / "kb")
        assert dets[0]["current"] == {"T__t01"} and _refs(
            yaml.safe_load((b6 / "review" / "kb" / "issues" / "R.yaml").read_text())
        ) == {"T__t01:3"}
        assert [g for _, g in credit(dets, "current", "runB", truth, same)] == ["G"]


if __name__ == "__main__":
    os.environ.setdefault("AUDIT_EVO_ALL_PLANTS", "1")
    main()
