"""Reproduce the author-approved scores from packaged records with Python 3."""

import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INPUTS = ROOT / "configs/final_v2"
ARMS = ("gpt", "qthink")


def read(path):
    return json.loads(path.read_text())


def rows(path):
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


def main():
    names = [r["submission"] for r in read(INPUTS / "qwen_replay.json")]
    definitions = read(INPUTS / "references.json")
    refs = {r["id"] for r in definitions}
    membership = read(INPUTS / "presence.json")
    presence = {sub: {ref for ref, members in membership.items() if sub in members}
                for sub in names}
    assert len(refs) == 116 and set(membership) == refs and len(names) == 21
    assert sum(len(presence[sub]) for sub in names[10:]) == 1000
    original_overlay = [r for r in rows(ROOT / "trials/cards.csv") if r["reference_ids"]]
    published = {(r["arm"], int(r["k"])): r for r in rows(ROOT / "tables/formal-results.csv")}
    results = {}
    for arm in ARMS:
        mapping = {card: set(found) for card, found in read(INPUTS / f"{arm}_mapping.json").items()}
        kinds = read(INPUTS / f"{arm}_card_detect_kinds.json")
        for row in read(ROOT / f"labels/{arm}-firstwrite-review.json"):
            kinds[row["card"]] = [item["kind"] for item in row["definition"]["detect"]]
        for row in original_overlay:
            if row["arm"] == arm:
                mapping[row["card_id"]] = set(row["reference_ids"].split(";"))
        acquired, exposed = set(), set()
        history = read(ROOT / f"configs/{arm}/replay.json")
        assert [row["submission"] for row in history] == names[:10]
        for k in range(11):
            if k:
                step = history[k-1]
                acquired.update(step["written"])
                exposed.update(presence[step["submission"]])
            discovered = set().union(*(mapping.get(card, ()) for card in acquired)) & exposed
            raw = read(ROOT / f"tables/detector-matrices/{arm}/K{k:02d}.json")
            assert list(raw["subs"]) == names and raw["model_calls"] == 0
            recognized = set()
            for sub in names[10:]:
                for card, trials in raw["subs"][sub]["known"].items():
                    if card in mapping and (trials or set(kinds[card]) - {"metric", "validity"}):
                        recognized.update((sub, ref) for ref in mapping[card] & presence[sub])
            results[arm, k] = (discovered, recognized)
    print("k,arm,discovery,recognized,holdout_pairs")
    for k in range(11):
        results["union", k] = tuple(left | right for left, right in
                                    zip(results["gpt", k], results["qthink", k], strict=True))
        for arm in (*ARMS, "union"):
            d, r = map(len, results[arm, k])
            row = published[arm, k]
            assert (d, r) == (int(row["discovery"]), int(row["recognized"])), (arm, k)
            print(f"{k},{arm},{d},{r},1000")


if __name__ == "__main__":
    main()
