"""Merge the v1 summary and verified host-local v2 cells."""

import argparse
import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIGS = ("qwen38_claude", "gpt61_sol_codex", "opus55_claude")


def read_table(path):
    with path.open(newline="") as stream:
        reader = csv.DictReader(stream)
        return reader.fieldnames, list(reader)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument("host_tables", nargs=2, type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    fields, original = read_table(args.original)
    plan = json.loads((ROOT / "configs/slice-addition.json").read_text())
    expected = {
        (config, task)
        for config in CONFIGS
        for task in plan["selection"]
    }
    assert len(original) == 63
    assert not expected.intersection(
        (row["config"], row["task_id"]) for row in original
    )
    additions = {}
    for path in args.host_tables:
        host_fields, host_rows = read_table(path)
        assert host_fields == fields
        for row in host_rows:
            key = row["config"], row["task_id"]
            assert key in expected and int(row["trials_planned"]) == 3, key
            if not int(row["trials_present"]):
                continue
            assert key not in additions, key
            for column in (
                "trials_present",
                "trials_counted",
                "trials_scored",
                "trials_with_model_calls",
                "trials_with_agent_duration",
            ):
                assert int(row[column]) == 3, (key, column, row[column])
            additions[key] = row
    assert set(additions) == expected, sorted(expected - set(additions))

    rows = sorted(
        (*original, *additions.values()),
        key=lambda row: (row["fault"], row["vendor"], row["config"]),
    )
    temp = args.output.with_suffix(".pending")
    with temp.open("x", newline="") as stream:
        writer = csv.DictWriter(stream, fields)
        writer.writeheader()
        writer.writerows(rows)
    temp.replace(args.output)
    print(f"Merged {len(original)} original cells and {len(additions)} added cells.")


if __name__ == "__main__":
    main()
