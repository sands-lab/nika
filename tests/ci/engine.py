"""Freeze working-catalog tasks into an engine image built from this checkout."""

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

import yaml

from nika.config import BENCHMARK_DIR
from nika.release.candidate_context import row_to_case
from nika.release.freeze import freeze_release
from nika.release.load_config import load_benchmark_input
from nika.release.materialize import write_cases_yaml
from nika.task_identity import task_id_for_row
from tests.ci.plan import ENGINE_TASKS

WORKING = BENCHMARK_DIR / "working"


def _smoke_row(scenario: str, failure: str, size: str) -> dict:
    return next(
        row
        for row in load_benchmark_input(WORKING / "pool" / scenario / f"{failure}.yaml")
        if (row.get("topo_size") or "") == size and not row.get("device_profile")
    )


def _rows_per_failure() -> list[dict]:
    """Take each failure's lightest working case, so a hosted runner can run it.

    When the catalog has a failure only at size l, take a smaller pool case.
    """

    def cost(row: dict) -> tuple:
        scenario = row["scenario"]
        return (
            row.get("backend") == "containerlab" or scenario == "min3clos",
            scenario in ("k8s_lab", "llmd_lab"),
            ("s", "m", "l").index(row.get("topo_size") or "s"),
        )

    rows: dict[str, dict] = {}
    for row in load_benchmark_input(WORKING / "cases.yaml"):
        best = rows.setdefault(row["failure"], row)
        if cost(row) < cost(best):
            rows[row["failure"]] = row
    for failure, large in rows.items():
        if large.get("topo_size") != "l":
            continue
        smaller = [
            row
            for path in sorted((WORKING / "pool").glob(f"*/{failure}.yaml"))
            for row in load_benchmark_input(path)
            if row.get("topo_size") != "l"
            and row.get("device_profile") in (None, "frr")
        ]
        rows[failure] = min(
            [*smaller, large],
            key=lambda row: (*cost(row), row["scenario"] != large["scenario"]),
        )
    return list(rows.values())


def freeze_engine_tasks(
    directory: Path, commit: str, *, every_failure: bool = False
) -> dict[str, str]:
    checks = {**ENGINE_TASKS, "sdn_rest": ("sdn_l3_clos", "healthy", "s")}
    tasks = {}
    rows = {}
    for runtime, task in checks.items():
        row = _smoke_row(*task)
        tasks[runtime] = task_id_for_row(row)
        rows[tasks[runtime]] = row
    if every_failure:
        rows.update((task_id_for_row(row), row) for row in _rows_per_failure())
    source = directory / "cases.yaml"
    write_cases_yaml(source, seed=42, cases=[row_to_case(r) for r in rows.values()])
    release = freeze_release(
        version="ci-working", source_cases=source, out_dir=directory / "ci-working"
    )
    release.manifest["splits"]["dev"]["sha256"] = hashlib.sha256(
        release.cases_path.read_bytes()
    ).hexdigest()
    release.manifest["engine"] = {
        "tag": commit,
        "image": f"nika/benchmark-engine:ci-{commit}",
        "api": {"version": 1},
    }
    (release.root / "RELEASE.yaml").write_text(
        yaml.safe_dump(release.manifest, sort_keys=False)
    )
    assert {task_id_for_row(row) for row in release.cases} == rows.keys()
    return tasks


def main() -> None:
    """Write the release to *directory* and add it to the commit's engine image."""
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("commit")
    parser.add_argument("--every-failure", action="store_true")
    args = parser.parse_args()
    args.directory.mkdir()
    tasks = freeze_engine_tasks(
        args.directory, args.commit, every_failure=args.every_failure
    )
    (args.directory / "tasks.json").write_text(json.dumps(tasks))
    base = f"nika/benchmark-engine:{args.commit}"
    subprocess.run(
        ["docker", "build", "-t", f"nika/benchmark-engine:ci-{args.commit}", "-f", "-"]
        + [str(args.directory)],
        input=f"FROM {base}\nCOPY ci-working /opt/nika/benchmark/releases/ci-working\n",
        text=True,
        check=True,
    )


if __name__ == "__main__":
    main()
