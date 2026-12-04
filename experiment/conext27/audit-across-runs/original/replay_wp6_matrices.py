"""Replay finalized WP6 KB snapshots using the archived deterministic matrix code."""

import importlib.util
import json
from pathlib import Path
import sys

from prepare_pilot import digest

WP = Path(__file__).resolve().parent
ARCHIVE = Path("audit-archive")
ARCHIVED_INVENTORY = ARCHIVE / "refexp/final/inputs/qwen_replay.json"
ARMS = {
    "gpt": ARCHIVE / "model2/gpt61",
    "qthink": ARCHIVE / "model2/qwen-rerun/think",
}


def main(arm):
    historical_path = ARMS[arm] / "scoring/replay_matrix.py"
    spec = importlib.util.spec_from_file_location("archived_matrix", historical_path)
    historical = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(historical)
    model = WP / "pilot" / arm
    replay = model / "replay"
    run = WP / "offline" / arm
    historical.INVENTORY = ARCHIVED_INVENTORY
    historical.SCORING = run / "scoring"
    historical.RESULTS = run / "results"
    completed = historical.read(replay / "replay.json")
    names = [row["submission"] for row in historical.read(ARCHIVED_INVENTORY)]
    assert [row["submission"] for row in completed] == names[:len(completed)]
    expected = {
        row["K"]: row["kb_sha256"]
        for line in (model / "extension-results.jsonl").read_text().splitlines()
        for row in [json.loads(line)] if row.get("kb_sha256")
    }
    if arm == "gpt":
        expected[6] = historical.read(model / "extension-start.json")["kb_sha256"]

    def source_snapshot(k, submissions):
        assert submissions == names and k <= len(completed)
        next_snapshot = replay / f"{k:02d}_{names[k]}" / "kb_before"
        if next_snapshot.is_dir():
            source = next_snapshot
        else:
            assert k == len(completed) and k in expected
            source = replay / "kb"
        if k in expected:
            assert digest(source) == expected[k], f"Checkpoint drift at {arm} K={k}"
        return source

    historical.source_snapshot = source_snapshot
    for k in range(6, len(completed) + 1):
        assert historical.replay_snapshot(k), (arm, k)


if __name__ == "__main__":
    main(sys.argv[1])
