"""Apply the final_v2 firing-frame and replacement-sampling rules at K=10."""

from collections import Counter, defaultdict
import csv
import json
import random
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from score_wp6_progress import INPUTS, ROOT, label, read, reviewed_mapping, write

ARCHIVE = INPUTS.parents[2]
FINAL = ARCHIVE / "refexp/final_v2/precision"
OUT = ROOT / "offline"
ARMS = ("gpt", "qthink")


def key(row):
    return row["card"], row["submission"]


def selected_refs(row):
    refs = row["present_refs"]
    return set(refs.split(";") if isinstance(refs, str) else refs)


def firing_frame(arm, mapping, kinds, presence):
    raw = read(OUT / arm / "results/raw/K10.json")
    assert raw["K"] == 10 and raw["model_calls"] == 0
    frame = defaultdict(list)
    for submission, data in sorted(raw["subs"].items()):
        for card, trials in sorted(data["known"].items()):
            refs = sorted(set(mapping.get(card, [])) & presence[submission])
            if not refs or (label(kinds[card]) == "aggregate_only" and not trials):
                continue
            kind = "+".join(sorted(kinds[card]))
            frame[kind].append(dict(arm=arm, card=card, submission=submission,
                                    detector_kind=kind, present_refs=refs, trials=sorted(trials)))
    return frame


def inherited(arm, frame):
    files = [FINAL / "both" / arm / "retained_judgments.json"]
    files.extend(sorted((FINAL / "replacements").glob(f"{arm}_*_judgments.json")))
    decisions = [r for path in files for r in read(path)]
    current = {key(row): row for rows in frame.values() for row in rows}
    return {
        key(row): row for row in decisions if key(row) in current
        and row["detector_kind"] == current[key(row)]["detector_kind"]
        and row["trial"] in current[key(row)]["trials"]
        and selected_refs(row) & set(current[key(row)]["present_refs"])
    }


def draw(arm, kind, units):
    rng = random.Random(f"20261120:{arm}:{kind}")
    return [row | {"id": f"{arm}_{kind}_{i:02d}", "trial": rng.choice(row["trials"])}
            for i, row in enumerate(rng.sample(units, min(20, len(units))), 1)]


def estimate(available, sample, population, changed, judgments):
    prior = Counter(r["judgment"] for r in available)
    outcomes = Counter(judgments.get((r["id"], *key(r), r["trial"]), "pending") for r in sample)
    if changed and sample:
        estimate_weight = (population - len(available)) / len(sample)
        s = prior["supported"] + estimate_weight * outcomes["supported"]
        u = prior["undecidable"] + estimate_weight * outcomes["undecidable"]
        missing = estimate_weight * outcomes["pending"]
    elif len(available) == population:
        s, u, missing = prior["supported"], prior["undecidable"], 0
    elif available:
        s = population * prior["supported"] / len(available)
        u = population * prior["undecidable"] / len(available)
        missing = 0
    else:
        s, u, missing = 0, 0, population
    return dict(retained=len(available), replacement=len(sample), reviewed_replacements=len(sample)-outcomes["pending"],
                pending_replacements=outcomes["pending"], supported_retained=prior["supported"],
                supported_replacements=outcomes["supported"], unsupported_replacements=outcomes["unsupported"],
                undecidable_replacements=outcomes["undecidable"], strict_low=s/population,
                strict_high=(s+missing)/population, optimistic_low=(s+u)/population,
                optimistic_high=(s+u+missing)/population)


def main():
    refs = read(INPUTS / "references.json")
    reference_classes = {row["id"]: row["class"] for row in refs}
    in_submission = read(INPUTS / "presence.json")
    names = [row["submission"] for row in read(INPUTS / "qwen_replay.json")]
    presence = {s: {r for r, runs in in_submission.items() if s in runs} for s in names}
    judgments = {}
    for filename in ("precision-k10-judgments.tsv", "precision-k10-manual.tsv"):
        judged_file = OUT / filename
        if judged_file.is_file():
            with judged_file.open() as handle:
                for r in csv.DictReader(handle, delimiter="\t"):
                    judgments[r["id"], *key(r), r["trial"]] = r["judgment"]
    packet_rows = []
    all_units = []
    strata = []
    for arm in ARMS:
        _, mapping, kinds = reviewed_mapping(arm, reference_classes, presence)
        frame = firing_frame(arm, mapping, kinds, presence)
        reused = inherited(arm, frame)
        baseline = read(FINAL / "both" / arm / "population.json")
        for kind, units in sorted(frame.items()):
            before = len(baseline.get(kind, []))
            changed = abs(len(units)-before) / before > .10 if before else True
            available = [reused[key(row)] for row in units if key(row) in reused]
            pool = [row for row in units if key(row) not in reused]
            sample = draw(arm, kind, pool) if changed else []
            for row in sample:
                packet_rows.append(row | {"present_refs": ";".join(row["present_refs"]),
                                          "trial_count": len(row["trials"]),
                                          "judgment": judgments.get((row["id"], *key(row), row["trial"]), "pending")})
            all_units.extend(units)
            stats = estimate(available, sample, len(units), changed, judgments)
            strata.append(dict(arm=arm, detector_kind=kind, k5_population=before, population=len(units),
                               changed_over_10pct=changed, **stats))
    write(OUT / "precision-k10-strata.csv", strata)
    if packet_rows:
        write(OUT / "precision-k10-draw.csv", [{k: v for k, v in r.items() if k != "trials"}
                                                for r in packet_rows])
    summary = []
    for arm in ARMS:
        rows = [row for row in strata if row["arm"] == arm]
        n = sum(row["population"] for row in rows)
        summary.append(dict(arm=arm, K=10, population=n,
                            **{key: sum(row[key] for row in rows)
                               for key in ("retained", "replacement", "pending_replacements",
                                           "supported_replacements", "unsupported_replacements",
                                           "undecidable_replacements")},
                            **{key: sum(row["population"] * row[key] for row in rows) / n
                               for key in ("strict_low", "strict_high", "optimistic_low",
                                           "optimistic_high")}))
        print(summary[-1])
    write(OUT / "precision-k10-summary.csv", summary)
    (OUT / "precision-k10-frame.json").write_text(json.dumps(all_units, indent=2) + "\n")


if __name__ == "__main__":
    main()
