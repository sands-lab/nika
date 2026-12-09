"""Select a compact benchmark subset using coverage-guided optimization."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import yaml

from nika.config import BENCHMARK_DIR
from nika.net_env.net_env_pool import (
    deployment_needs_licensed_images,
    list_all_net_envs,
)
from nika.problems.combinations import check_multi_fault_task, combination_for_row
from nika.workflows.benchmark.candidate_context import collapse_candidates, row_to_case
from nika.workflows.benchmark.coverage_report import build_coverage_report
from nika.workflows.benchmark.load_config import load_candidate_catalog
from nika.workflows.benchmark.multi_fault import row_member_problems
from nika.workflows.benchmark.pool_audit import eligible_candidates
from nika.workflows.benchmark.selection import select_benchmark_cases

DEFAULT_POOL = BENCHMARK_DIR / "working" / "pool"
DEFAULT_OUTPUT = BENCHMARK_DIR / "working" / "cases.yaml"


def write_selected_catalog(
    *,
    pool: Path | None = None,
    output: Path | None = None,
    seed: int = 42,
    skip_audit: bool = False,
) -> dict[str, Any]:
    """Select cases from the candidate pool and write ``working/cases.yaml``."""
    pool_path = pool or DEFAULT_POOL
    output_path = output or DEFAULT_OUTPUT
    raw_rows = load_candidate_catalog(pool_path)
    candidates = (
        collapse_candidates(raw_rows, seed=seed)
        if skip_audit
        else eligible_candidates(str(pool_path), seed=seed)
    )
    # Releases only depend on openly available images (see preflight_release);
    # native router profiles (``device_profile: iosxr`` / ``routeros``) do not.
    specs = list_all_net_envs()
    candidates = [
        row
        for row in candidates
        if row["scenario"] not in specs
        or not deployment_needs_licensed_images(
            row["scenario"], row.get("device_profile")
        )
    ]

    # Tested combination tasks pass through unsampled; the coverage-guided
    # selector and its contract apply to single-fault and healthy tasks.
    multi_fault = [row for row in candidates if len(row_member_problems(row)) > 1]
    candidates = [row for row in candidates if len(row_member_problems(row)) <= 1]
    cases, _ = select_benchmark_cases(candidates, seed=seed)
    coverage = build_coverage_report(
        selected_cases=cases,
        pool_candidates=candidates,
    )
    if not coverage["selection_contract"]["passed"]:
        raise ValueError(
            f"Selected cases violate benchmark contract: {coverage['selection_contract']}"
        )

    for row in multi_fault:
        check_multi_fault_task(row)
        name = combination_for_row(row)
        if name is None:
            raise ValueError(
                f"Candidate {row.get('candidate_option_id')} is not a tested "
                "catalog combination"
            )
        cases.append({**row_to_case(row), "slice": "multi_fault", "combination": name})
    coverage["multi_fault_tasks"] = len(multi_fault)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        yaml.safe_dump(
            {
                "selection": {
                    "seed": seed,
                },
                "cases": cases,
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    coverage["output"] = str(output_path)
    return coverage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--pool",
        type=Path,
        default=DEFAULT_POOL,
        help="Candidate pool directory",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="Selected flat cases YAML output path",
    )
    parser.add_argument("--seed", type=int, default=42, help="Selection random seed")
    parser.add_argument(
        "--skip-audit",
        action="store_true",
        help="Skip pool audit gate (not recommended)",
    )
    args = parser.parse_args(argv)

    coverage = write_selected_catalog(
        pool=args.pool,
        output=args.output,
        seed=args.seed,
        skip_audit=args.skip_audit,
    )
    summary = coverage["summary"]
    print("selected benchmark")
    for key, value in summary.items():
        print(f"  {key}: {value}")
    print(f"comparison_vs_baseline: {coverage['comparison_vs_baseline']}")
    print(f"Wrote {coverage['output']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
