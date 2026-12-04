"""Summarize the published tables without regrading any trial."""

import argparse
import csv
from pathlib import Path
from statistics import mean

METRICS = (
    "detection_score", "localization_f1", "rca_f1", "requests", "tool_calls",
    "input_tokens", "output_tokens", "agent_duration_sec",
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    for name in ("main", "without-offline"):
        with (args.root / f"tables/{name}.csv").open(newline="") as stream:
            rows = list(csv.DictReader(stream))
        print(name, "scored trials", sum(int(row["trials_counted"]) for row in rows))
        for step, size in (("s→m", "m"), ("m→l", "l")):
            paired = [
                row for row in rows
                if row["size"] == size and int(row["paired_trials_from_previous"] or "0")
            ]
            print(step, "faults", len(paired), "pairs",
                  sum(int(row["paired_trials_from_previous"]) for row in paired))
            for metric in METRICS:
                values = [float(row[f"delta_from_previous_{metric}"]) for row in paired
                          if row[f"delta_from_previous_{metric}"]]
                print(f"  {metric} {mean(values):+.3f}" if values else f"  {metric} unavailable")


if __name__ == "__main__":
    main()
