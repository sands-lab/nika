"""Recompute WP6 scores with the independently reviewed card edges."""

import csv
import sys
from pathlib import Path

REVIEW = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(REVIEW.parent))
from score_wp6_progress import INPUTS, RAW, ROOT, label, read, reviewed_mapping


def records(path):
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


def metrics(arm, mapping, kinds, names, presence):
    steps = read(ROOT / "pilot" / arm / "replay/replay.json")
    assert [step["submission"] for step in steps] == names[:10]
    learned, exposed = set(), set()
    for k in range(11):
        if k:
            step = steps[k-1]
            learned.update(step["written"])
            exposed.update(presence[step["submission"]])
        discovered = set().union(*(mapping.get(card, ()) for card in learned)) & exposed
        raw_dir = RAW[arm] if k <= 5 else ROOT / "offline" / arm / "results/raw"
        raw = read(raw_dir / f"K{k:02d}.json")
        assert list(raw["subs"]) == names and raw["model_calls"] == 0
        recognized = set()
        for name in names[10:]:
            for card, witness in raw["subs"][name]["known"].items():
                if card in mapping and (witness or label(kinds[card]) != "aggregate_only"):
                    recognized.update((name, ref) for ref in mapping[card] & presence[name])
        yield discovered, recognized


def main():
    names = [row["submission"] for row in read(INPUTS / "qwen_replay.json")]
    references = {row["id"] for row in read(INPUTS / "references.json")}
    memberships = read(INPUTS / "presence.json")
    presence = {name: {r for r, submissions in memberships.items() if name in submissions}
                for name in names}
    denominator = sum(len(presence[name]) for name in names[10:])
    assert len(references) == 116 and len(names) == 21 and denominator == 1000
    decisions = {row["card_id"]: row for row in records(REVIEW / "decisions.csv")}
    queue = records(ROOT / "offline" / "author-card-review.csv")
    assert len(decisions) == len(queue) == 291
    assert set(decisions) == {row["card"] for row in queue}

    scores = {}
    for arm in RAW:
        _, original, kinds = reviewed_mapping(arm, references, presence)
        scores[arm, "baseline"] = list(metrics(arm, original, kinds, names, presence))
        updated = {card: set(ids) for card, ids in original.items()}
        packets = {row["card"]: row for row in read(ROOT / "offline" / f"{arm}-firstwrite-review.json")}
        for row in queue:
            if row["arm"] != arm:
                continue
            decision = decisions[row["card"]]
            if decision["decision"] != "maps":
                assert not decision["reference_ids"]
                continue
            ids = set(decision["reference_ids"].split(";"))
            assert ids <= references and row["card"] not in updated
            allowed = ids & presence[row["submission"]]
            if allowed:
                updated[row["card"]] = allowed
                kinds[row["card"]] = [item["kind"] for item in packets[row["card"]]["definition"]["detect"]]
        scores[arm, "reviewed"] = list(metrics(arm, updated, kinds, names, presence))

        # A scope dispute in the blind sample is a separate edge-removal sensitivity.
        sensitivity = {card: ids.copy() for card, ids in updated.items()}
        for row in records(REVIEW / "accepted-recheck.csv"):
            if row["arm"] == arm and row["agreement"] == "disagreement":
                sensitivity[row["card_id"]].remove(row["original_ref"])
        scores[arm, "disputed_edge_removed"] = list(metrics(arm, sensitivity, kinds, names, presence))

    expected = {(row["analysis"], row["arm"], int(row["K"])): int(row["count"])
                for row in records(ROOT / "offline" / "results.csv")
                if row["stratum"] == "all" and row["mapping"] == "reviewed_lower_bound"}
    fieldnames = ["mapping", "K", "arm", "discovery", "discovery_delta", "exposed",
                  "recognized", "recognition_delta", "holdout_pairs"]
    writer = csv.DictWriter(sys.stdout, fieldnames=fieldnames, lineterminator="\n")
    writer.writeheader()
    for state in ("baseline", "reviewed", "disputed_edge_removed"):
        for k in range(11):
            by_arm = {arm: scores[arm, state][k] for arm in RAW}
            by_arm["union"] = tuple(a | b for a, b in zip(by_arm["gpt"], by_arm["qthink"]))
            for arm, (discovered, recognized) in by_arm.items():
                key = arm, k
                prior_discovery = expected["discovery", *key]
                prior_recognition = expected["fixed_holdout_recognition", *key]
                if state == "baseline":
                    assert (len(discovered), len(recognized)) == (prior_discovery, prior_recognition)
                writer.writerow(dict(mapping=state, K=k, arm=arm, discovery=len(discovered),
                                     discovery_delta=len(discovered)-prior_discovery,
                                     exposed=len(set().union(*(presence[n] for n in names[:k]))),
                                     recognized=len(recognized),
                                     recognition_delta=len(recognized)-prior_recognition,
                                     holdout_pairs=denominator))


if __name__ == "__main__":
    main()
