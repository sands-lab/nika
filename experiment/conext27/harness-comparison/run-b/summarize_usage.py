"""Summarize the upstream billing receipts by WP5 pilot attempt."""

import csv
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

root = Path(__file__).resolve().parent
fields = [
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "extended_cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
]
records = defaultdict(list)
for line in (root / "usage.jsonl").read_text().splitlines():
    record = json.loads(line)
    records[record["trial"]].append(record)

with (root / "pilot-usage.csv").open("w", newline="") as file:
    writer = csv.writer(file)
    writer.writerow(["trial", "billed_requests", "http_errors", "unknown_usage", *fields, "cost_usd"])
    for trial, entries in sorted(records.items()):
        billed = [entry for entry in entries if entry["state"] == "billed"]
        cost = sum((Decimal(entry["usd"]) for entry in billed), Decimal(0))
        writer.writerow([
            trial,
            len(billed),
            sum(entry["state"] == "http_error" for entry in entries),
            sum(entry["state"] == "unknown_usage" for entry in entries),
            *(sum(entry.get(field, 0) for entry in billed) for field in fields),
            str(cost),
        ])
