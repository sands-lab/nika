"""Derive a reviewer package with audit-process metadata removed from record texts.

The verify agents wrote process notes into record titles and summaries ("Narrowed:",
"Merged <ids>", "(Merged from ...)", "MERGED: folds in ..."), at rates that differ by
arm, and these notes name original record ids. One rule set, applied to both arms,
removes only metadata and keeps every defect statement:

  tags      process tag words (Narrowed, NARROWED, MERGED, KEPT) at the start of a
            text or sentence, or before a colon/parenthesis, are dropped, with a
            following "to"/"off"; the text they introduce stays
  merge     a sentence or parenthetical that, without tag words, record ids and
            connectives, has nothing left (it only says what was merged) is dropped
  ids       remaining knowledge-base record ids (UPPER-CASE-WITH-HYPHENS) and replay
            step folders (NN_YYYYMMDD_...) are cross-references and are removed, with
            the separators they leave
  recurs    "Recurs ..." sentences and parentheticals are treated like merge notes

Text that may be metadata but also carries content is kept and listed as a residual
cue; sheets with residual cues go to a separate list, out of the main blind review.
Only record lines of candidate and record sheets change; evidence sheets, evidence
files and label tables are copied as they are. The source package is not modified.

Writes <staging>/reviewer-v2/ (with manifest.sha256), <staging>/analysis/
derive_reviewer.json (rule counts, cue rates by arm before and after, residual
sheets, evidence checks) and <staging>/private/transform_log.tsv (every change).

Usage: derive_reviewer.py <staging dir>
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import shutil
from collections import Counter, defaultdict
from pathlib import Path

ID = re.compile(r"\b[A-Z][A-Z0-9]*(?:-[A-Z0-9]+){2,}\b")
# Replay step folders ("06_20261012_claude_code_gemma_4_31b_it"): replay metadata.
STEP = re.compile(r"\b\d{2}_\d{8}_[a-z0-9_]+\b")
TAG = re.compile(
    r"(?:(?<=^)|(?<=[\s(.;]))(NARROWED|Narrowed|MERGED|Merged|KEPT|Kept)\s*[:(]\s*"
)
MERGE_START = re.compile(
    r"^\(?\s*(merged?|merges|merged from|folds? in|merged duplicates?|duplicate of|recurs)\b",
    re.I,
)
FILLER = re.compile(
    r"\[record\]|\b(merged?|merges|from|into|this|that|the|a|an|and|or|duplicates?|"
    r"same|claim|record|records|folds?|in|of|with|as|at|its|source|sources|similar|"
    r"proposal|proposals|existing|which|is|are|was|were|root|cause|behavior|behaviour|with|on)\b|[,;:().\s/]",
    re.I,
)
SENT_TAG = re.compile(
    r"(^|(?<=[.;!?]\s))(?:NARROWED|Narrowed)\b\.?\s*(?:(?:to|off)\b\s*)?"
)
CUE = re.compile(
    r"\b(merged?|merges|narrowed|recur(?!sion)\w*|earlier (?:run|audit|submission)s?|"
    r"previous (?:run|audit)s?|prior (?:run|audit)s?|across runs|other runs|seen again|"
    r"existing record|already (?:recorded|known)|known (?:issue|record|defect))\b",
    re.I,
)
REC_LINE = re.compile(r"^(- record `[0-9a-f]{12}` \([^)]*\): )(.*)$")


def sentences(t: str) -> list[str]:
    return re.split(r"(?<=[.!?;])\s+", t)


def tidy(t: str) -> str:
    """Drop the separators an id removal leaves behind."""
    t = re.sub(r"\(\s*(?:[/,;]\s*)*\)", "", t)
    t = re.sub(r"\(\s*[/,;]\s*", "(", t)
    t = re.sub(r"\s*[/,;]\s*\)", ")", t)
    return re.sub(r"\s{2,}", " ", t)


def clean(text: str, log: list, sheet: str) -> str:
    before = text
    t = STEP.sub("[record]", ID.sub("[record]", text))
    t2 = TAG.sub("", t)
    t2 = SENT_TAG.sub("", t2)
    if t2 != t:
        log.append((sheet, "tags", t, t2))
    t = t2

    # parentheticals that only list merged records
    def paren(m: re.Match) -> str:
        inner = m.group(1)
        if MERGE_START.match(inner) and not FILLER.sub("", inner):
            return ""
        return m.group(0)

    t2 = re.sub(r"\(([^()]*)\)", paren, t)
    if t2 != t:
        log.append((sheet, "merge_paren", t, t2))
    t = t2
    kept = []
    for s in sentences(t):
        if MERGE_START.match(s.strip()) and not FILLER.sub("", s):
            log.append((sheet, "merge_sentence", s, ""))
            continue
        kept.append(s)
    t = " ".join(kept)
    # Remaining record ids are cross-references, metadata: remove them.
    t2 = tidy(t.replace("[record]", ""))
    if t2 != t:
        log.append((sheet, "ids", t, t2))
    t = t2.strip()
    if t != before and not t:
        # never empty a record text: keep the id-masked original instead
        t = tidy(ID.sub("", before)).strip()
        log.append((sheet, "kept_nonempty", before, t))
    return t


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("staging", type=Path)
    a = ap.parse_args()
    st = a.staging
    src, dst = st / "reviewer", st / "reviewer-v2"
    if dst.exists():
        raise SystemExit(f"{dst} exists")
    shutil.copytree(src, dst)
    (dst / "manifest.sha256").unlink()
    key = list(csv.DictReader(open(st / "private" / "unblinding.tsv"), delimiter="\t"))
    arm_of = {r["sheet"]: r["arm"] for r in key if r["kind"] == "sheet" and r["arm"]}

    log: list[tuple] = []
    cues_before, cues_after = defaultdict(Counter), defaultdict(Counter)
    ids_after = Counter()
    residual, evidence_ok, n_sheets = [], 0, Counter()
    for sheet, arm in sorted(arm_of.items()):
        p = dst / "sheets" / f"{sheet}.md"
        lines = p.read_text().split("\n")
        out, i = [], 0
        while i < len(lines):
            line = lines[i]
            m = REC_LINE.match(line)
            if m:
                title = m.group(2)
                summary = (
                    lines[i + 1]
                    if i + 1 < len(lines) and lines[i + 1].startswith("  ")
                    else None
                )
                for t in [title] + ([summary] if summary else []):
                    for c in CUE.finditer(t):
                        cues_before[arm][c.group(0).lower()] += 1
                new_title = clean(title, log, sheet)
                out.append(m.group(1) + new_title)
                texts = [new_title]
                if summary is not None:
                    new_summary = "  " + clean(summary.strip(), log, sheet)
                    out.append(new_summary)
                    texts.append(new_summary)
                    i += 1
                for t in texts:
                    found = [c.group(0).lower() for c in CUE.finditer(t)]
                    for c in found:
                        cues_after[arm][c] += 1
                    ids_after[arm] += t.count("[record]")
                    if found:
                        residual.append(
                            {
                                "sheet": sheet,
                                "arm": arm,
                                "cues": ",".join(found),
                                "text": t[:300],
                            }
                        )
            else:
                out.append(line)
            i += 1
        text = "\n".join(out)
        p.write_text(text)
        n_sheets[arm] += 1
        # every record keeps its current-run trials and some text
        blocks = re.findall(
            r"- record `[0-9a-f]{12}` \([^)]*\): (.*)\n  (.*)\n  current-run trials: (.+)",
            text,
        )
        if all(b[2].strip() and (b[0].strip() or b[1].strip()) for b in blocks):
            evidence_ok += 1

    residual_sheets = sorted({r["sheet"] for r in residual})
    priv = st / "private"
    with open(priv / "transform_log.tsv", "w") as f:
        w = csv.writer(f, delimiter="\t", lineterminator="\n")
        w.writerow(["sheet", "rule", "before", "after"])
        w.writerows(log)
    (dst / "residual_cue_sheets.txt").write_text("\n".join(residual_sheets) + "\n")
    report = {
        "rule_counts": dict(Counter(r[1] for r in log)),
        "sheets_by_arm": dict(n_sheets),
        "cue_counts_before": {a: dict(c) for a, c in cues_before.items()},
        "cue_counts_after": {a: dict(c) for a, c in cues_after.items()},
        "cue_rate_after_per_sheet": {
            a: round(sum(c.values()) / n_sheets[a], 3) for a, c in cues_after.items()
        },
        "record_id_tokens_after": dict(ids_after),
        "record_id_tokens_per_sheet": {
            a: round(ids_after[a] / n_sheets[a], 3) for a in n_sheets
        },
        "residual_cue_sheets": len(residual_sheets),
        "residual_cue_sheets_by_arm": dict(Counter(arm_of[s] for s in residual_sheets)),
        "sheets_with_all_records_keeping_trials_and_text": evidence_ok,
        "sheets_checked": sum(n_sheets.values()),
    }
    (st / "analysis" / "derive_reviewer.json").write_text(json.dumps(report, indent=2))
    with open(st / "analysis" / "residual_cues.tsv", "w") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["sheet", "arm", "cues", "text"],
            delimiter="\t",
            lineterminator="\n",
        )
        w.writeheader()
        w.writerows(residual)
    for d in (dst, priv):
        files = sorted(
            x for x in d.rglob("*") if x.is_file() and x.name != "manifest.sha256"
        )
        (d / "manifest.sha256").write_text(
            "".join(
                f"{hashlib.sha256(x.read_bytes()).hexdigest()}  {x.relative_to(d)}\n"
                for x in files
            )
        )
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
