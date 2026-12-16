"""Materialize structured root-cause labels on benchmark YAML cases."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from nika.failures.rca import UnresolvedRootCauseError
from nika.failures.registry import get_failure_class
from nika.incident import is_healthy_case
from nika.release.load_config import read_benchmark_document
from nika.release.materialize import (
    materialize_case,
    materialize_cases,
    write_cases_yaml,
)
from nika.task import resolve_incident
from nika.utils.yaml_io import check_output_file, write_yaml_atomic

__all__ = [
    "materialize_case",
    "materialize_cases",
    "migrate_benchmark_yaml",
    "write_cases_yaml",
]


def migrate_benchmark_yaml(
    *,
    input_path: str | Path,
    output_path: str | Path,
    report_path: str | Path,
    allow_unresolved: bool = False,
) -> dict[str, Any]:
    src = Path(input_path)
    sources: set[Path] = set()
    data = read_benchmark_document(src, sources=sources)
    output, report_file = Path(output_path), Path(report_path)
    if report_file.resolve() in sources or report_file.resolve() == output.resolve():
        raise ValueError(
            "The migration report needs a separate path from all tasks and the output"
        )
    if output.resolve() in sources and output.resolve() != src.resolve():
        raise ValueError(f"Cannot overwrite a referenced task: {output}")
    for path in (output, report_file):
        check_output_file(path)
    cases = data["cases"]
    env_cache: dict[tuple[Any, ...], Any] = {}
    unresolved: list[dict[str, Any]] = []
    migrated: list[dict[str, Any]] = []

    for index, row in enumerate(cases):
        names, _ = resolve_incident(row)
        try:
            for name in names:
                if not is_healthy_case(name) and get_failure_class(name) is None:
                    raise UnresolvedRootCauseError(f"Unknown failure {name!r}.")
            migrated.append(materialize_case(row, env_cache=env_cache))
        except UnresolvedRootCauseError as exc:
            failed = dict(row)
            failed["root_causes_status"] = "unresolved"
            failed["root_causes_error"] = str(exc)
            migrated.append(failed)
            unresolved.append(
                {
                    "index": index,
                    "scenario": str(row.get("scenario")),
                    "failure": "+".join(names),
                    "topo_size": row.get("topo_size") or None,
                    "inject": row.get("inject") or {},
                    "reason": str(exc),
                }
            )

    report = {
        "input": str(src),
        "output": str(output_path),
        "case_count": len(cases),
        "resolved": len(cases) - len(unresolved),
        "unresolved_count": len(unresolved),
        "unresolved": unresolved,
    }
    write_yaml_atomic(report_file, report)
    if unresolved and not allow_unresolved:
        raise UnresolvedRootCauseError(
            f"{len(unresolved)} case(s) could not be migrated; see {report_path}"
        )
    selection = data.get("selection")
    seed = data.get(
        "seed", selection.get("seed") if isinstance(selection, dict) else None
    )
    write_cases_yaml(output, seed=seed, cases=migrated)
    return report
