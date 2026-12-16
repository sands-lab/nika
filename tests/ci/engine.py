"""Freeze the engine smoke tasks from the current working pool for CI."""

import hashlib
import json
import sys
from pathlib import Path

import yaml

from nika.config import BENCHMARK_DIR
from nika.release.candidate_context import row_to_case
from nika.release.freeze import freeze_release
from nika.release.load_config import load_benchmark_input
from nika.release.materialize import write_cases_yaml
from nika.task_identity import task_id_for_row
from tests.ci.plan import ENGINE_TASKS


def freeze_engine_tasks(directory: Path, commit: str) -> dict[str, str]:
    checks = {**ENGINE_TASKS, "sdn_rest": ("sdn_l3_clos", "healthy", "m")}
    cases = []
    for scenario, failure, size in checks.values():
        path = BENCHMARK_DIR / "working" / "pool" / scenario / f"{failure}.yaml"
        cases.append(
            next(
                row
                for row in load_benchmark_input(path)
                if (row.get("topo_size") or "") == size
                and not row.get("device_profile")
            )
        )
    source = directory / "cases.yaml"
    write_cases_yaml(source, seed=42, cases=[row_to_case(row) for row in cases])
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
    return {
        runtime: task_id_for_row(row)
        for runtime, row in zip(checks, release.cases, strict=True)
    }


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    directory.mkdir()
    tasks = freeze_engine_tasks(directory, sys.argv[2])
    (directory / "tasks.json").write_text(json.dumps(tasks))
