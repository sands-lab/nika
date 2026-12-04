"""Make the full WP2 case list only from completed admission and restore receipts."""

import argparse
import csv
import hashlib
import json
from pathlib import Path

import yaml
from nika.config import REPO_ROOT
from nika.workflows.benchmark.load_config import (
    load_benchmark_yaml,
    normalize_benchmark_row,
)
from nika.workflows.benchmark.trials import expand_trials, task_id_for_row

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
mode = parser.add_mutually_exclusive_group()
mode.add_argument("--confirmed", action="store_true")
mode.add_argument("--addition", action="store_true")
mode.add_argument("--vendor-expansion", action="store_true")
args = parser.parse_args()
stem = (
    "slice-confirmed"
    if args.confirmed
    else "slice-addition"
    if args.addition or args.vendor_expansion
    else "slice"
)
with (root / "rows.csv").open() as stream:
    rows = list(csv.DictReader(stream))
tally_name = "fault-tally-v2.csv" if args.vendor_expansion else "fault-tally.csv"
with (root / "admission" / tally_name).open() as stream:
    tally = list(csv.DictReader(stream))
assert len(rows) == 35 and len(tally) == 7
if not args.confirmed and any(row["admission"] not in {"pass", "fail"} for row in rows):
    raise SystemExit("Admission is still in progress or has incomplete evidence.")
faults = {row["fault"] for row in tally if row["decision"] == "include"}
if len(faults) < 4:
    raise SystemExit(f"Only {len(faults)} faults passed the inclusion rule.")

restores = {}
for path in (root / "firecracker/receipts").glob("*.json"):
    data = path.read_bytes()
    receipt = json.loads(data)
    if receipt["verification"]["ready"] and not receipt.get("error"):
        for task_id in receipt["task_ids"]:
            assert task_id not in restores, task_id
            restores[task_id] = {
                "key": receipt["key"],
                "path": str(path.relative_to(root)),
                "sha256": hashlib.sha256(data).hexdigest(),
            }

included = [
    row for row in rows if row["fault"] in faults and row["admission"] == "pass"
]
minimum_twins = 2 if args.vendor_expansion else 3
for fault in faults:
    vendors = {row["vendor"] for row in included if row["fault"] == fault}
    assert "frr" in vendors and len(vendors - {"frr"}) >= minimum_twins, fault
if args.confirmed:
    included = [row for row in included if row["fault"] != "ospf_interface_not_enabled"]
elif args.addition:
    included = [row for row in included if row["fault"] == "ospf_interface_not_enabled"]
    if not included:
        raise SystemExit("The final OSPF fault contributes no additional rows.")
elif args.vendor_expansion:
    original = json.loads((root / "configs/slice.json").read_text())
    original_tasks = set(original["selection"])
    assert original_tasks <= {row["task_id"] for row in included}
    included = [row for row in included if row["task_id"] not in original_tasks]
    if not included:
        raise SystemExit("The revised threshold contributes no additional rows.")
selection = {}
for row in included:
    task_id = row["task_id"]
    assert row["oracle_receipt"] and Path(row["oracle_receipt"]).is_file(), task_id
    native = root / (row["retry_receipt"] or row["audit_receipt"])
    selection[task_id] = {
        "fault": row["fault"],
        "vendor": row["vendor"],
        "native_receipt": str(native.relative_to(root)),
        "native_receipt_sha256": hashlib.sha256(native.read_bytes()).hexdigest(),
        "restore": restores[task_id],
    }

release = REPO_ROOT / "benchmark/releases/0.3.0/dev.yaml"
body = release.read_text()
cases = [
    case
    for case in yaml.safe_load(body)["cases"]
    if task_id_for_row(normalize_benchmark_row(case)) in selection
]
matrix = root / "configs" / f"{stem}.yaml"
matrix.write_text(
    body.splitlines()[0] + "\n" + yaml.safe_dump({"cases": cases}, sort_keys=False)
)
loaded = load_benchmark_yaml(matrix, include_metadata=True)
assert len(loaded) == len(selection)
assert {task_id_for_row(row) for row in loaded} == set(selection)
trials = expand_trials(loaded, 3)
assert len({trial.trial_id for trial in trials}) == len(trials) == 3 * len(included)
plan = {
    "source": "612dfa49d29e86e74d9e9775fa16799630730179",
    "release": "0.3.0",
    "split": "dev",
    "matrix_sha256": hashlib.sha256(matrix.read_bytes()).hexdigest(),
    "trials_per_task": 3,
    "trials_per_config": len(trials),
    "selection": selection,
}
if args.vendor_expansion:
    plan["inclusion_minimum_twins"] = minimum_twins
(root / "configs" / f"{stem}.json").write_text(json.dumps(plan, indent=2) + "\n")
print(
    json.dumps(
        {
            "faults": sorted(faults),
            "tasks": len(selection),
            "trials_total": 3 * len(trials),
        }
    )
)
