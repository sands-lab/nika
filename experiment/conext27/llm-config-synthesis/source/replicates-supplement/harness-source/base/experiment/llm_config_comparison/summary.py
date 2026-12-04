"""Export one row per recorded variant, system and attempt."""

import csv
import json


def write_summary(root):
    columns = ("variant", "system", "round", "L1", "L2", "L3", "batfish", "status")
    rows = [
        json.loads(path.read_text())
        for path in sorted(root.glob("*/*/round-*/result.json"))
    ]
    rows.sort(key=lambda row: (row["variant"], row["system"], row["round"]))
    with (root / "summary.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    table = [
        "| " + " | ".join(columns) + " |",
        "| " + " | ".join(["---"] * len(columns)) + " |",
    ]
    table.extend(
        "| " + " | ".join(str(row.get(key, "")) for key in columns) + " |"
        for row in rows
    )
    (root / "summary.md").write_text("\n".join(table) + "\n")
