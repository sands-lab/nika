"""Run the one-time WP4 extension after native admission closes."""

import csv
import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

from nika.config import REPO_ROOT
from nika.firecracker.base import ensure_base
from nika.firecracker.image import image_key
from nika.utils.session_artifacts import write_json_atomic
from nika.workflows.benchmark.load_config import normalize_benchmark_row
from nika.workflows.benchmark.trials import task_id_for_row


def egress_preflight_failure(trial):
    run = json.loads((trial / "run.json").read_text())
    if run.get("outcome") == "success":
        return False
    calls = trial / "model_calls.jsonl"
    if calls.is_file() and any(
        json.loads(line).get("llm_request")
        for line in calls.read_text().splitlines()
        if line.strip()
    ):
        return False
    for path in (trial / "nika.jsonl", trial / "run.json"):
        if not path.is_file():
            continue
        payload = path.read_text()
        if all(
            s in payload
            for s in (
                "with allow_internet_access=False",
                "not enforce egress isolation",
                "reached 1.1.1.1",
            )
        ):
            return True
    return False


root = Path(__file__).resolve().parents[1]
admission = root / "admission"
firecracker = root / "firecracker"
receipts = firecracker / "v2-receipts"
receipts.mkdir(exist_ok=True)
incident_path = root / "v2-egress-incidents.json"
incidents = {}
write_json_atomic(incident_path, incidents)
allowed = (admission / "v2-one-time-cases.txt").read_text().splitlines()
assert len(allowed) == 5
for key in allowed:
    if not (admission / f"attempt-v2/receipts/{key}__r0.json").is_file():
        raise SystemExit(f"The approved native recheck has no receipt: {key}")

subprocess.run([sys.executable, str(admission / "refresh-receipts.py")], check=True)
rows = list(csv.DictReader((admission / "receipts.csv").open()))
tally = list(csv.DictReader((admission / "fault-tally.csv").open()))
candidate_groups = {
    (r["scenario"], r["fault"]) for r in rows if r["case_id"] in allowed
}
assert len(candidate_groups) == 4
qualifies = [
    (r["scenario"], r["fault"])
    for r in tally
    if r["decision"] == "include" and (r["scenario"], r["fault"]) in candidate_groups
]
print(f"Native-qualified extension triplets: {qualifies}", flush=True)
if not qualifies:
    (root / "v2-extension-outcome.json").write_text("{}\n")
    raise SystemExit(0)

release = REPO_ROOT / "benchmark/releases/0.3.0"
header = (release / "dev.yaml").read_text().splitlines()[0]
source_rows = {
    task_id_for_row(normalize_benchmark_row(row)): row
    for split in ("dev", "test")
    for row in yaml.safe_load((release / f"{split}.yaml").read_text())["cases"]
}
variants = json.loads((firecracker / "scenario-plan.json").read_text())
by_task = {task_id: var for var in variants for task_id in var["task_ids"]}
old_root = Path.home() / "nika/runtime/firecracker/conext-wp4"
new_root = old_root.with_name("conext-wp4-v2")
new_root.mkdir(exist_ok=True)
for directory in ("base", "firecracker"):
    if not (new_root / directory).exists():
        subprocess.run(
            ["cp", "-a", "--reflink=always", str(old_root / directory), str(new_root)],
            check=True,
        )
(new_root / "images").mkdir(exist_ok=True)
environment = {
    **os.environ,
    "NIKA_RUN_CONFIG": str(firecracker / "v2-execution.yaml"),
    "NIKA_STATE_DIR": str(firecracker / "v2-state"),
}
assert os.environ["NIKA_RUN_CONFIG"] == environment["NIKA_RUN_CONFIG"]
# The benchmark prebuilder refreshes the base before comparing snapshot keys.
# Accept restores against the refreshed base so that the runner opens the same images.
base = ensure_base()
base_receipt = {
    "source_commit": "612dfa49d29e86e74d9e9775fa16799630730179",
    "previous_base": json.loads((old_root / "base/base.json").read_text()),
    "extension_base": json.loads((base / "base.json").read_text()),
}
(firecracker / "v2-base.json").write_text(json.dumps(base_receipt, indent=2) + "\n")
outcome = {}
for scenario, fault in qualifies:
    group = f"{scenario}__{fault}"
    task_ids = [
        r["task_id"] for r in rows if (r["scenario"], r["fault"]) == (scenario, fault)
    ]
    assert len(task_ids) == 3
    plan = [by_task[task] for task in task_ids]
    for item in plan:
        key = image_key(item["variant"])
        target = new_root / "images" / key
        if target.exists():
            continue
        previous = firecracker / f"receipts/{key}.json"
        source = old_root / "images" / key
        if (
            previous.is_file()
            and source.is_dir()
            and json.loads(previous.read_text())["verification"]["ready"]
        ):
            subprocess.run(
                ["cp", "-a", "--reflink=always", str(source), str(target)],
                check=True,
            )
    if any(
        list(receipts.glob(f"{image_key(item['variant'])}.failed-*.json"))
        and not (receipts / f"{image_key(item['variant'])}.json").is_file()
        for item in plan
    ):
        outcome[group] = "blocked_by_restore"
        continue
    plan_path = firecracker / f"v2-{group}.json"
    plan_path.write_text(json.dumps(plan, indent=2) + "\n")
    with (firecracker / f"v2-{group}-run.log").open("x") as log:
        verify = subprocess.run(
            [
                sys.executable,
                "-u",
                str(firecracker / "verify-scenarios.py"),
                str(plan_path),
                str(receipts),
                "--disk-reserve-gib",
                "0",
            ],
            env=environment,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
        )
    if verify.returncode:
        outcome[group] = "blocked_by_restore"
        print(f"{group}: restore not accepted. See {log.name}", flush=True)
        continue
    config_dir = root / "configs/v2"
    config_dir.mkdir(exist_ok=True)
    matrix = config_dir / f"{group}.yaml"
    matrix.write_text(
        header
        + "\n"
        + yaml.safe_dump(
            {"cases": [source_rows[task] for task in task_ids]}, sort_keys=False
        )
    )
    results = root / "results/gpt61_sol_codex/v2"
    results.mkdir(exist_ok=True)
    with (results / f"{group}.log").open("x") as log:
        launched = subprocess.run(
            ["bash", str(root / "configs/run-full-batch.sh"), group, "v2"],
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
        )
    attempts = sorted((results / group / "trials").glob("*/run.json"))
    retries = [
        path.parent.name for path in attempts if egress_preflight_failure(path.parent)
    ]
    if retries:
        destination = root / "results/gpt61_sol_codex/v2-egress-retry"
        destination.mkdir(exist_ok=True)
        for trial in retries:
            original = results / group / "trials" / trial
            replacement = destination / group / "trials" / trial
            incidents[trial] = {
                "failure_class": "agentenv_egress_preflight_failed",
                "requests": 0,
                "original": original.relative_to(root).as_posix(),
                "retry": replacement.relative_to(root).as_posix(),
                "retry_outcome": "pending",
                "retry_same_preflight_failure": False,
            }
        write_json_atomic(incident_path, incidents)
        with (destination / f"{group}.log").open("x") as log:
            retried = subprocess.run(
                [
                    "bash",
                    str(root / "configs/run-full-batch.sh"),
                    group,
                    "v2-egress-retry",
                    *retries,
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
                check=False,
            )
        for trial in retries:
            replacement = destination / group / "trials" / trial
            receipt = replacement / "run.json"
            record = json.loads(receipt.read_text()) if receipt.is_file() else {}
            incidents[trial].update(
                retry_outcome=record.get("outcome")
                or record.get("status")
                or "no_trial_record",
                retry_same_preflight_failure=receipt.is_file()
                and egress_preflight_failure(replacement),
            )
        write_json_atomic(incident_path, incidents)
    outcome[group] = "runner_exited" if launched.returncode == 0 else "runner_error"
    if retries and retried.returncode:
        outcome[group] = "runner_error"
    print(f"{group}: {outcome[group]}", flush=True)
(root / "v2-extension-outcome.json").write_text(json.dumps(outcome, indent=2) + "\n")
