"""Summarize completed snapshot experiment timings and existing resource samples."""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import time
from collections import defaultdict
from pathlib import Path

from experiment.convergence.records import completed_record


def read(path: Path) -> dict:
    return json.loads(path.read_text())


def counters(text: str) -> dict:
    return {
        key: int(value) for key, value in (line.split() for line in text.splitlines())
    }


def resources(run: Path, mode: str, allocated_memory_mib: int) -> dict:
    """Use the existing ready/+60 observations; do not start new samplers."""
    a = read(run / "tool_windows_0.json")["cpu_alignment"]
    b = read(run / "tool_windows_60.json")["cpu_alignment"]
    delay = (
        read(run / "dump_60.json")["dump_started_after_ready_sec"]
        - read(run / "dump_0.json")["dump_started_after_ready_sec"]
    )
    if mode == "native":

        def groups(record):
            return {
                v["usage"]["cgroup"]: v["usage"] for v in record["containers"].values()
            }

        before, after = groups(a), groups(b)
        delta = (
            sum(
                counters(after[group]["cgroup_counters"]["cpu.stat"])["usage_usec"]
                - counters(before[group]["cgroup_counters"]["cpu.stat"])["usage_usec"]
                for group in before.keys() & after.keys()
            )
            / 1e6
        )
        cores = delta / delay if before.keys() == after.keys() and delay > 0 else None
        memory = sum(
            int(v["cgroup_counters"]["memory.current"]) for v in after.values()
        )
        memory_scope = "sum of container cgroup memory.current, includes cache"
    else:
        before, after = a["vm_usage"], b["vm_usage"]
        delta = sum(
            after[k] - before[k] for k in ("user_cpu_ticks", "system_cpu_ticks")
        )
        cores = (
            delta / after["ticks_per_second"] / delay
            if before["pid"] == after["pid"] and delay > 0
            else None
        )
        memory = after["rss_bytes"]
        memory_scope = "QEMU RSS"
        if mode == "incus":
            identity = read(run / "image_identity.json")
            if identity["snapshot"]["config"].get("limits.memory.hugepages") == "true":
                memory += allocated_memory_mib * 2**20
                memory_scope = "QEMU RSS plus configured preallocated VM HugeTLB RAM"
        if mode == "firecracker":
            memory = allocated_memory_mib * 2**20
            memory_scope = (
                "configured microVM RAM with hugepages; RSS excludes guest RAM"
            )
    return {
        "cpu_budget_cores": len(b["cpus"]),
        "observed_window_s": delay,
        "average_workload_cores": cores,
        "pool_utilization_percent": cores / len(b["cpus"]) * 100
        if cores is not None
        else None,
        "memory_gib_t60": memory / 2**30,
        "memory_scope": memory_scope,
    }


def csv_write(path: Path, rows: list[dict]) -> None:
    if not rows:
        return
    with path.open("w") as output:
        writer = csv.DictWriter(output, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    manifest = read(args.root / "manifest.json")
    rows, summary, preparations = [], [], []
    groups = defaultdict(list)
    for variant in manifest["variants"]:
        vid, params = variant["id"], variant["params"]
        for mode in ("native", "firecracker", "incus"):
            base = args.root / "internal" / vid
            build = base / f"{mode}-build.json"
            creation = read(build)["prepare_sec"] if build.exists() else None
            if creation is not None:
                preparations.append(
                    {
                        "variant": vid,
                        "scenario": params["scenario"],
                        "method": mode,
                        "snapshot_creation_s": creation,
                        "samples": 1,
                        "source": str(build.relative_to(args.root)),
                    }
                )
            for run in sorted((base / mode).glob("run_*")):
                record = completed_record(run)
                if record is None:
                    continue
                meta = read(record)
                observed = dict(meta["deployment_params"])
                if "topo_size" not in params and observed.get("topo_size") is None:
                    observed.pop("topo_size", None)
                if observed != params:
                    raise ValueError(f"Deployment parameters differ: {run}")
                timings = meta["timings"]
                row = {
                    "variant": vid,
                    "scenario": params["scenario"],
                    "profile": params.get("device_profile", ""),
                    "method": mode,
                    "repeat": meta["index"],
                    "startup_ready_s": timings[
                        "deploy_sec" if mode == "native" else "prepare_sec"
                    ],
                    "pure_restore_s": timings.get("restore_sec"),
                    "cleanup_s": timings.get("teardown_sec"),
                    "collection_status": "complete"
                    if record.name == "meta.json"
                    else "partial_state_export",
                    "consistency_input_complete": record.name == "meta.json",
                    "resource_error": None,
                    "source": str(run.relative_to(args.root)),
                }
                try:
                    measured = resources(run, mode, variant["vm_memory_mib"])
                except (KeyError, ValueError, OSError) as exc:
                    measured = {
                        key: None
                        for key in (
                            "cpu_budget_cores",
                            "observed_window_s",
                            "average_workload_cores",
                            "pool_utilization_percent",
                            "memory_gib_t60",
                            "memory_scope",
                        )
                    }
                    row["resource_error"] = repr(exc)
                row.update(measured)
                rows.append(row)
                groups[(vid, mode)].append(row)
            selected = groups[(vid, mode)]
            if not selected:
                continue

            def median(key):
                values = [row[key] for row in selected if row[key] is not None]
                return statistics.median(values) if values else None

            summary.append(
                {
                    "variant": vid,
                    "scenario": params["scenario"],
                    "profile": params.get("device_profile", ""),
                    "method": mode,
                    "completed_repeats": len(selected),
                    "state_complete_repeats": sum(
                        row["consistency_input_complete"] for row in selected
                    ),
                    "expected_repeats": 3,
                    "startup_ready_s_values": json.dumps(
                        [r["startup_ready_s"] for r in selected]
                    ),
                    "startup_ready_s_median": median("startup_ready_s"),
                    "pure_restore_s_values": json.dumps(
                        [r["pure_restore_s"] for r in selected]
                    ),
                    "pure_restore_s_median": median("pure_restore_s"),
                    "snapshot_creation_s": creation,
                    "snapshot_creation_samples": int(creation is not None),
                    "cpu_budget_cores": selected[0]["cpu_budget_cores"],
                    "average_workload_cores_median": median("average_workload_cores"),
                    "pool_utilization_percent_median": median(
                        "pool_utilization_percent"
                    ),
                    "memory_gib_t60_median": median("memory_gib_t60"),
                    "memory_scope": selected[0]["memory_scope"],
                }
            )
    csv_write(args.out / "runs.csv", rows)
    csv_write(args.out / "summary.csv", summary)
    csv_write(args.out / "snapshot-creation.csv", preparations)
    (args.out / "status.json").write_text(
        json.dumps(
            {
                "updated_epoch": time.time(),
                "completed_internal_runs": len(rows),
                "state_complete_runs": sum(
                    row["consistency_input_complete"] for row in rows
                ),
                "expected_internal_runs": len(manifest["variants"]) * 9,
                "external_results": "Reported separately; full-host 16-CPU context",
                "source_root": str(args.root),
                "resource_window": "Existing ready to +60 observations, approximately 60 seconds; excludes shared host daemons",
                "memory_limit": "Point sample, not peak; native cgroup, QEMU RSS plus configured preallocated HugeTLB RAM when enabled, and microVM configured hugepage RAM have different accounting scopes",
                "snapshot_storage": "Collected from completed snapshot files separately; do not sum CoW-referenced disk bytes as exclusive storage",
            },
            indent=2,
        )
        + "\n"
    )


if __name__ == "__main__":
    main()
