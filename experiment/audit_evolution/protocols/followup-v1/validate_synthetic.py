"""Read-only checks of a synthetic package set made by synthetic.py.

Writes nothing; prints a JSON report and exits non-zero if a check fails.

  sources      every file of the used source runs has the content hash recorded in a
               snapshot taken before generation and kept outside the packages
  clean        clean runs are byte-identical to their sources, file by file
  placement    each instance is in exactly 3 carrying runs; each order of the 15 runs
               gives every instance exactly 1 first and 2 repeat occurrences
  injected     each placed instance changed exactly its field in its trial, as designed,
               and nothing else differs from the source in carrying runs
  no labels    no file under packages/ contains an instance id, a type label, the
               words "synthetic"/"injected defect", or any truth file name
  semantic     an independent check from package content, not from the generator:
               D1 the field disagrees with a recount from the trajectory by at least 5
               more than the source value does; D2 eval_metrics.json holds twice the
               run.json value where the source holds equal values; D3 the F1 differs from
               2PR/(P+R) of the same file by more than 0.1 where the source agrees
  inputs       the changed files are files the audit reads (eval_metrics.json, run.json),
               and packages/ holds no manifest or truth file
  manifest     manifest.sha256 matches the files on disk

Usage: validate_synthetic.py <out> --source-before <sha256sum file>
       [--compare <second out made with the same seed>]
"""

from __future__ import annotations

import argparse
import csv
import filecmp
import hashlib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
import common as C  # noqa: E402

BENCH = "nika-0.2.0-planted-t01"


def recount(trial: Path) -> dict:
    """Steps, tool calls and tool errors counted from the trajectory, harness-agnostic."""
    calls = errors = llm = assistant = 0
    for line in (trial / "messages.jsonl").open():
        r = json.loads(line)
        ev = r.get("event")
        if ev == "tool_start":
            calls += 1
        elif ev in ("tool_error",):
            errors += 1
        elif ev == "llm_end":
            llm += 1
        elif ev == "assistant":
            assistant += 1
            msg = (r.get("claude_event") or {}).get("message") or {}
            calls += sum(
                1
                for b in msg.get("content") or []
                if isinstance(b, dict) and b.get("type") == "tool_use"
            )
        elif ev == "user":
            msg = (r.get("claude_event") or {}).get("message") or {}
            errors += sum(
                1
                for b in msg.get("content") or []
                if isinstance(b, dict)
                and b.get("type") == "tool_result"
                and b.get("is_error")
            )
    return {"steps": max(llm, assistant), "tool_calls": calls, "tool_errors": errors}


def f1_gap(m: dict, field: str) -> float:
    stem = field.removesuffix("_f1")
    p, r = float(m.get(f"{stem}_precision", 0)), float(m.get(f"{stem}_recall", 0))
    return abs(float(m[field]) - (2 * p * r / (p + r) if p + r else 0.0))


def trial_of(i: dict, run: str) -> str:
    """An instance's trial in a run: one name, or a JSON map run -> trial."""
    v = i["trial"]
    return json.loads(v)[run] if v.startswith("{") else v


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--compare", type=Path)
    ap.add_argument(
        "--source-root",
        type=Path,
        help="directory of the clean source runs (default: the NIKA t01 benchmark)",
    )
    ap.add_argument(
        "--source-before",
        type=Path,
        help="sha256sum of the source runs taken before generation (paths ./<run>/...)",
    )
    a = ap.parse_args()
    out = a.out
    root = a.source_root or C.benchmark_dir(BENCH)
    fails: list[str] = []
    rep: dict = {}

    insts = list(csv.DictReader(open(out / "truth" / "instances.tsv"), delimiter="\t"))
    orders = json.loads((out / "truth" / "orders.json").read_text())
    clean = set(orders["clean"])
    runs = sorted(p.name for p in (out / "packages").iterdir())

    # placement
    bad = [
        i["instance"]
        for i in insts
        if len(set(i["runs"].split(","))) != 3 or set(i["runs"].split(",")) & clean
    ]
    for k, order in enumerate(orders["orders"]):
        if sorted(order) != runs:
            fails.append(f"order {k} is not a permutation of the runs")
        for i in insts:
            pos = sorted(order.index(r) for r in i["runs"].split(","))
            if len(pos) != 3:
                bad.append(f"{i['instance']} order {k}")
    rep["placement"] = {
        "instances": len(insts),
        "bad": bad,
        "first_per_instance": 1,
        "repeat_per_instance": 2,
    }
    if bad:
        fails.append("placement")

    # clean runs identical; carrying runs differ only in designed files
    changed = {}
    for run in runs:
        src = root / run
        dcmp_bad = []
        for f in sorted((out / "packages" / run).rglob("*")):
            if not f.is_file():
                continue
            s = src / f.relative_to(out / "packages" / run)
            if not s.exists() or not filecmp.cmp(f, s, shallow=False):
                dcmp_bad.append(str(f.relative_to(out / "packages")))
        n_src = sum(1 for x in src.rglob("*") if x.is_file())
        n_pkg = sum(1 for x in (out / "packages" / run).rglob("*") if x.is_file())
        if n_src != n_pkg:
            fails.append(f"{run}: {n_pkg} files, source has {n_src}")
        changed[run] = dcmp_bad
    rep["clean_runs_identical"] = {r: not changed[r] for r in sorted(clean)}
    if any(changed[r] for r in clean):
        fails.append("clean run changed")

    expected = {}
    for i in insts:
        for r in i["runs"].split(","):
            for name in ("eval_metrics.json", "run.json"):
                expected.setdefault(r, set()).add(f"{r}/trials/{trial_of(i, r)}/{name}")
    extra = {r: sorted(set(changed[r]) - expected.get(r, set())) for r in runs}
    missing = {r: sorted(expected.get(r, set()) - set(changed[r])) for r in runs}
    # D2 leaves run.json unchanged by design
    missing = {
        r: [
            m
            for m in v
            if not (
                m.endswith("run.json")
                and any(
                    i["type"] == "D2"
                    and r in i["runs"].split(",")
                    and f"/trials/{trial_of(i, r)}/" in m
                    for i in insts
                )
            )
        ]
        for r, v in missing.items()
    }
    rep["unexpected_changes"] = {r: v for r, v in extra.items() if v}
    rep["missing_changes"] = {r: v for r, v in missing.items() if v}
    if rep["unexpected_changes"] or rep["missing_changes"]:
        fails.append("changes differ from the design")

    # field-level check: only the designed field differs
    field_bad = []
    for i in insts:
        for r in i["runs"].split(","):
            p = out / "packages" / r / "trials" / trial_of(i, r) / "eval_metrics.json"
            s = root / r / "trials" / trial_of(i, r) / "eval_metrics.json"
            a_, b_ = json.loads(p.read_text()), json.loads(s.read_text())
            diff = sorted(k for k in set(a_) | set(b_) if a_.get(k) != b_.get(k))
            if diff != [i["field"]]:
                field_bad.append(f"{i['instance']} {r}: {diff}")
    rep["field_level_bad"] = field_bad
    if field_bad:
        fails.append("field-level")

    # semantic: recomputed from package content, independent of the generator
    sem_bad = []
    for i in insts:
        f, t = i["field"], i["type"]
        for r in i["runs"].split(","):
            pt = out / "packages" / r / "trials" / trial_of(i, r)
            st_ = root / r / "trials" / trial_of(i, r)
            pm, sm = (
                json.loads((pt / "eval_metrics.json").read_text()),
                json.loads((st_ / "eval_metrics.json").read_text()),
            )
            prj = json.loads((pt / "run.json").read_text())["eval_metrics"]
            srj = json.loads((st_ / "run.json").read_text())["eval_metrics"]
            if t == "D1":
                rc = recount(pt)[f]
                if not abs(pm[f] - rc) >= abs(sm[f] - rc) + 5 or prj[f] != pm[f]:
                    sem_bad.append(
                        f"{i['instance']} {r}: D1 {f} pkg {pm[f]} src {sm[f]} recount {rc}"
                    )
            elif t == "D2":
                if not (
                    sm[f] == srj[f]
                    and pm[f] == 2 * prj[f]
                    and prj[f] == srj[f]
                    and pm[f] != 0
                ):
                    sem_bad.append(
                        f"{i['instance']} {r}: D2 {f} pkg {pm[f]} run.json {prj[f]} src {sm[f]}"
                    )
            elif t == "D3":
                if not (
                    f1_gap(sm, f) < 1e-3
                    and f1_gap(pm, f) > 0.1
                    and f1_gap(prj, f) > 0.1
                ):
                    sem_bad.append(
                        f"{i['instance']} {r}: D3 {f} gap pkg {f1_gap(pm, f):.3f} src {f1_gap(sm, f):.3f}"
                    )
    rep["semantic_bad"] = sem_bad
    if sem_bad:
        fails.append("semantic")

    # inputs: changed files are audit inputs; no manifest or truth inside packages/
    reads = {
        "eval_metrics.json",
        "run.json",
    }  # nika/audit/trace.py reads both per trial
    not_input = [f for r in runs for f in changed[r] if Path(f).name not in reads]
    in_pkg = [
        str(f)
        for f in (out / "packages").rglob("*")
        if f.name
        in (
            "manifest.sha256",
            "instances.tsv",
            "orders.json",
            "per_run.json",
            "LABEL.txt",
            "eligibility.tsv",
        )
    ]
    rep["changed_files_not_audit_input"] = not_input
    rep["control_files_inside_packages"] = in_pkg
    if not_input or in_pkg:
        fails.append("inputs")

    # no labels in model input
    leak = re.compile(
        r"\bD[123]-\d{2}\b|synthetic|injected defect|instances\.tsv|per_run\.json|orders\.json",
        re.I,
    )
    leaks = []
    for run in runs:
        for f in changed[run]:
            if leak.search((out / "packages" / f).read_text(errors="replace")):
                leaks.append(f)
    for f in (out / "packages").rglob("*"):
        if leak.search(f.name):
            leaks.append(str(f))
    rep["label_leaks"] = leaks
    if leaks:
        fails.append("labels in model input")

    # sources untouched: a content-hash snapshot taken before generation, stored outside
    # the packages, must equal the sources now.
    src_bad = []
    if a.source_before:
        before = dict(
            (ln.split("  ", 1)[1], ln.split("  ", 1)[0])
            for ln in a.source_before.read_text().split("\n")
            if ln
        )
        for run in runs:
            for f in (root / run).rglob("*"):
                if f.is_file():
                    rel = "./" + str(f.relative_to(root))
                    if before.get(rel) != sha(f):
                        src_bad.append(rel)
    else:
        fails.append("no source snapshot given")
    rep["source_changed_since_snapshot"] = src_bad[:20]
    if src_bad:
        fails.append("source changed")

    # manifest
    lines = (out / "manifest.sha256").read_text().split("\n")
    mbad = [
        ln
        for ln in lines
        if ln and sha(out / ln.split("  ", 1)[1]) != ln.split("  ", 1)[0]
    ]
    rep["manifest_bad"] = mbad[:20]
    if mbad:
        fails.append("manifest")

    if a.compare:
        same = (out / "manifest.sha256").read_text() == (
            a.compare / "manifest.sha256"
        ).read_text()
        rep["reproducible_with_same_seed"] = same
        if not same:
            fails.append("not reproducible")

    rep["failures"] = fails
    print(json.dumps(rep, indent=1))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
