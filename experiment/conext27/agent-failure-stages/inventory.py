"""Verify the five trajectory packages and compute S1 per catalog root cause."""

from collections import Counter, defaultdict
import csv
import hashlib
import json
from pathlib import Path

import yaml
from nika.problems.rca import RootCause
from nika.problems.registry import get_problem_class
from nika.workflows.benchmark.trials import case_key_for_row

from s1 import hit_rows
from trajectory import ROOT, SUBMISSIONS, read_calls

HF_REVISION = "04fcd6ea825295d0655085b67e6eeefefdff7685"


def verify_snapshot(submission, tree):
    path = Path("trajectories/0.2.0") / submission
    expected = {k: v for k, v in tree.items() if k.startswith(f"{path}/")}
    actual = {str(p.relative_to(ROOT)) for p in (ROOT / path).rglob("*") if p.is_file()}
    assert actual == expected.keys(), (submission, len(actual), len(expected))
    for name, meta in expected.items():
        data = (ROOT / name).read_bytes()
        git_header = f"blob {len(data)}\0".encode()
        digest = (hashlib.sha256(data).hexdigest() if "lfs_sha256" in meta
                  else hashlib.sha1(git_header + data).hexdigest())
        assert len(data) == meta["size"] and digest == meta.get("lfs_sha256", meta["blob_id"]), name
    return len(actual)


def main():
    tree = json.loads((ROOT / ".cache/huggingface/trees" / f"{HF_REVISION}.json").read_text())["files"]
    catalogs = {
        rev: {case_key_for_row(r): r for r in yaml.safe_load(Path(f"inputs/test-{rev}.yaml").read_text())["cases"]}
        for rev in "AB"
    }
    fields = defaultdict(lambda: defaultdict(Counter))
    event_coverage = defaultdict(Counter)
    stages = []
    for sub, rev in SUBMISSIONS.items():
        file_count = verify_snapshot(sub, tree)
        dates = ROOT / "trajectories/0.2.0" / sub / "trials"
        leaderboard = Path("inputs/submissions/0.2.0") / sub / "results/trials"
        expected = {f"{key}__t{i:02}": key for key in catalogs[rev] for i in (1, 2, 3)}
        assert expected.keys() == {p.name for p in dates.iterdir() if p.is_dir()}
        assert expected.keys() == {p.parent.name for p in leaderboard.glob("*/result.json")}
        gt_mismatch = []
        metrics_mismatch = []
        start = len(stages)
        for trial_id, task in sorted(expected.items()):
            trial = dates / trial_id
            case = catalogs[rev][task]
            truth = [RootCause.model_validate(raw) for raw in case.get("root_causes", [])]
            recorded = json.loads((trial / "ground_truth.json").read_text())
            actual_truth = {RootCause.model_validate(r).pair_key() for r in recorded["root_causes"]}
            if actual_truth != {r.pair_key() for r in truth}:
                gt_mismatch.append(trial_id)
            pinned = json.loads((leaderboard / trial_id / "result.json").read_text())
            local = json.loads((trial / "eval_metrics.json").read_text())
            if pinned["metrics"] != local:
                metrics_mismatch.append(trial_id)
            calls = read_calls(trial / "messages.jsonl")
            if not truth:
                continue
            types = {r.fault_type for r in truth}
            for line in (trial / "nika.jsonl").open():
                event = json.loads(line)
                name, data = event["event"], event.get("data", {})
                if name == "fault_presence_recheck":
                    fault = data.get("fault")
                    if fault in types:
                        phase = data.get("phase")
                        event_coverage[fault][f"presence/{phase}/{data.get('result')}"] += 1
                        fields[fault][f"presence/{phase}"].update((data.get("evidence") or {}).keys())
                elif name in {"failure_injected", "failure_verified", "network_change"} and len(types) == 1:
                    fault = next(iter(types))
                    event_coverage[fault][name] += 1
                    if name == "failure_injected":
                        keys = (data.get("resolved_params") or {})
                    elif name == "failure_verified":
                        keys = (data.get("verify_result") or {}).get("details") or {}
                    else:
                        keys = data
                    fields[fault][name].update(keys.keys())
            for fault in truth:
                rows = hit_rows(calls, fault.resource.model_dump())
                stages.append([sub, rev, task, trial_id, fault.fault_type, fault.resource_id,
                               int(bool(rows)), json.dumps(rows)])
        subset = stages[start:]
        print(f"{sub}: {len(expected)} trials, {file_count} verified files, "
              f"{sum(r[-2] for r in subset)}/{len(subset)} S1 hits, "
              f"{len(gt_mismatch)} truth differences, {len(metrics_mismatch)} metric differences")
        if gt_mismatch:
            print("Recorded truth differs:", " ".join(gt_mismatch))
        if metrics_mismatch:
            print("Recorded metrics differ:", " ".join(metrics_mismatch))
    with Path("s1.csv").open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["submission", "revision", "task", "trial", "fault_type",
                         "resource_id", "s1", "s1_call_rows"])
        writer.writerows(stages)
    taxonomy = {}
    for r in stages:
        fault = r[4]
        if fault in taxonomy:
            continue
        cls = get_problem_class(fault, release="0.2.0")
        taxonomy[fault] = {"family": str(cls.failure_domain), "source": cls.__module__.removeprefix("nika.").replace(".", "/") + ".py",
                           "events": event_coverage[fault], "fields": fields[fault]}
    Path("witness_sources.json").write_text(json.dumps(taxonomy, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
