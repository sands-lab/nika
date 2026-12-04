"""Score fixed-holdout recognition and discovery from frozen and reviewed edges."""

import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ARCHIVE = Path("audit-archive")
INPUTS = ARCHIVE / "refexp/final/inputs"
RAW = {
    "gpt": ARCHIVE / "model2/gpt61/results/raw",
    "qthink": ARCHIVE / "model2/qwen-rerun/think/results/raw",
}
STRATA = ("all", "trajectory_evidence", "aggregate_only")


def read(path):
    return json.loads(path.read_text())


def label(kinds):
    return "aggregate_only" if set(kinds) <= {"metric", "validity"} else "trajectory_evidence"


def add(rows, values, arm, k, analysis, state, denominator):
    for name in STRATA:
        rows.append(dict(analysis=analysis, arm=arm, K=k, stratum=name, mapping=state,
                         count=len(values[name]), denominator=denominator,
                         fraction=len(values[name])/denominator if denominator else ""))


def sets():
    return {name: set() for name in STRATA}


def write(path, rows):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="") as stream:
        table = csv.DictWriter(stream, fieldnames=list(rows[0]))
        table.writeheader()
        table.writerows(rows)
    tmp.replace(path)


def reviewed_mapping(arm, references, presence):
    base = read(INPUTS / f"{arm}_mapping.json")
    kinds = read(INPUTS / f"{arm}_card_detect_kinds.json")
    packets = {row["card"]: row for row in read(ROOT / "offline" / f"{arm}-firstwrite-review.json")}
    overlay = {card: set(refs) for card, refs in base.items()}
    with (ROOT / "offline/reviewed-edges.tsv").open() as stream:
        for edge in csv.DictReader(stream, delimiter="\t"):
            if edge["arm"] != arm:
                continue
            card = packets[edge["card"]]
            assert int(edge["K"]) == card["K"] and edge["ref"] in references
            assert edge["ref"] in presence[card["submission"]]
            assert edge["citation"] in card["definition"]["provenance"]["refs"]
            overlay.setdefault(card["card"], set()).add(edge["ref"])
            kinds[card["card"]] = [entry["kind"] for entry in card["definition"]["detect"]]
    return base, overlay, kinds


def main():
    names = [r["submission"] for r in read(INPUTS / "qwen_replay.json")]
    references = {r["id"]: r["class"] for r in read(INPUTS / "references.json")}
    pres = read(INPUTS / "presence.json")
    presence = {name: {ref for ref, runs in pres.items() if name in runs} for name in names}
    holdout = names[10:]
    den = sum(len(presence[name]) for name in holdout)
    assert den == 1000 and len(references) == 116
    output, classes = [], []
    all_recognition, all_discovery = {}, {}
    for arm in RAW:
        base, overlay, kinds = reviewed_mapping(arm, references, presence)
        steps = read(ROOT / "pilot" / arm / "replay/replay.json")
        for mapping_state, mapping in (("frozen_edges_only", base), ("reviewed_lower_bound", overlay)):
            learned, exposed = set(), set()
            found = sets()
            old_count = 0
            for k in range(len(steps) + 1):
                if k:
                    step = steps[k - 1]
                    exposed.update(presence[step["submission"]])
                    for card in set(step["written"]) - learned:
                        if card in mapping:
                            found[label(kinds[card])].update(mapping[card])
                    learned.update(step["written"])
                found["all"] = found["trajectory_evidence"] | found["aggregate_only"]
                seen = {s: ids & exposed for s, ids in found.items()}
                all_discovery[arm, mapping_state, k] = seen
                add(output, seen, arm, k, "discovery", mapping_state, len(exposed))
                classes.append(dict(arm=arm, K=k, mapping=mapping_state,
                                    new_discoveries=len(seen["all"])-old_count,
                                    cumulative_discoveries=len(seen["all"])))
                old_count = len(seen["all"])
                raw_dir = RAW[arm] if k <= 5 else ROOT/"offline"/arm/"results/raw"
                raw_file = raw_dir / f"K{k:02d}.json"
                if not raw_file.is_file():
                    continue
                raw = read(raw_file)
                assert list(raw["subs"]) == names and raw["model_calls"] == 0
                pairs = sets()
                for name in holdout:
                    for card, witness in raw["subs"][name]["known"].items():
                        if card not in mapping:
                            continue
                        stratum = label(kinds[card])
                        if stratum == "aggregate_only" and not witness:
                            continue
                        pairs[stratum].update((name, ref) for ref in set(mapping[card]) & presence[name])
                pairs["all"] = pairs["trajectory_evidence"] | pairs["aggregate_only"]
                all_recognition[arm, mapping_state, k] = pairs
                add(output, pairs, arm, k, "fixed_holdout_recognition", mapping_state, den)
    for table, analysis, target in ((all_discovery, "discovery", None),
                                    (all_recognition, "fixed_holdout_recognition", den)):
        for key, left in table.items():
            arm, mapping_state, k = key
            if arm != "gpt" or ("qthink", mapping_state, k) not in table:
                continue
            right = table["qthink", mapping_state, k]
            union = {stratum: left[stratum] | right[stratum] for stratum in STRATA}
            total = target if target is not None else len(set().union(*(presence[n] for n in names[:k])))
            add(output, union, "union", k, analysis, mapping_state, total)
    write(ROOT / "offline/results.csv", output)
    write(ROOT / "offline/discovery-progress.csv", classes)
    for row in output:
        if row["mapping"] == "reviewed_lower_bound" and row["stratum"] == "all" and row["K"] >= 5:
            print(row["analysis"], row["arm"], row["K"], row["count"], row["denominator"])


if __name__ == "__main__":
    main()
