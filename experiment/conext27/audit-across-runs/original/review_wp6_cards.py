"""Extract first-written audit cards and rank references for offline review."""

from collections import Counter
import json
import math
from pathlib import Path
import re

import yaml

ROOT = Path(__file__).resolve().parent
INPUTS = Path("audit-archive/refexp/final/inputs")
ARMS = ("gpt", "qthink")
WORDS = re.compile(r"[a-z0-9][a-z0-9_]*")
STOP = set("the a an in on and to that was is of by for at with from this which it its "
           "as or not are using used reports agent can report trial fault benchmark "
           "instead during due after before first tool result output failed failure".split())


def read(path):
    return json.loads(path.read_text())


def tokens(text):
    return set(WORDS.findall(text.lower())) - STOP


def main():
    refs = read(INPUTS / "references.json")
    reference_terms = {
        r["id"]: tokens(r["id"].replace("-", " ") + " " + r["title"]) for r in refs
    }
    counts = Counter(word for terms in reference_terms.values() for word in terms)
    weights = {word: math.log((1 + len(refs)) / (1 + n)) for word, n in counts.items()}
    for arm in ARMS:
        path = ROOT / "pilot" / arm / "replay"
        stages = read(path / "replay.json")
        baseline = read(INPUTS / f"{arm}_mapping.json")
        active = set()
        entries = []
        for i, step in enumerate(stages):
            fresh = [card for card in step["written"] if card not in active]
            active.update(step["written"])
            if i < 5:
                continue
            latest = i == len(stages) - 1
            snapshot = path / "kb" if latest else path / f"{i+1:02d}_{stages[i+1]['submission']}" / "kb_before"
            for c in fresh:
                definition = snapshot / "issues" / f"{c}.yaml"
                y = yaml.safe_load(definition.read_text())
                text = tokens(" ".join([y["title"], y.get("summary", ""), c.replace("-", " ")]))
                ranked = sorted(
                    (
                        (sum(weights[w] for w in terms & text) / max(1, len(terms))**0.5, ref)
                        for ref, terms in reference_terms.items()
                    ),
                    reverse=True,
                )
                entries.append(dict(arm=arm, K=i + 1, submission=step["submission"], card=c,
                                    source=str(definition), definition=y, baseline=baseline.get(c, []),
                                    candidates=[{"ref": ref, "score": round(score, 4)}
                                                for score, ref in ranked[:8] if score > 0]))
        target = ROOT / "offline" / f"{arm}-firstwrite-review.json"
        target.write_text(json.dumps(entries, indent=2) + "\n")
        print(arm, len(entries), dict(Counter(row["K"] for row in entries)))


if __name__ == "__main__":
    main()
