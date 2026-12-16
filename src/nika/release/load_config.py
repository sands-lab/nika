"""Load benchmark case definitions from YAML."""

from __future__ import annotations

from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

import yaml

from nika.failures.rca.models import FaultResource
from nika.incident import HEALTHY_FAILURE
from nika.net_env.isp.identity import ISP_OPTION_KEYS
from nika.task import Task, resolve_incident, task_definition, validate_inject_values
from nika.task_identity import (
    benchmark_option_id,
    task_id_matches_pair,
)
from nika.utils.yaml_io import load_yaml


def normalize_benchmark_row(
    row: dict[str, Any], *, release: str | None = None
) -> dict[str, Any]:
    """Resolve the task and keep release-owned dataset metadata separate."""
    if release is None:
        return Task.model_validate(row).to_row()
    from nika.release.network_identity import DATASET_METADATA_FIELDS

    data = dict(row)
    metadata = {
        key: data.pop(key)
        for key in (*DATASET_METADATA_FIELDS, "objectives")
        if key in data
    }
    return {**Task.model_validate(data).to_row(), **metadata}


def frozen_catalog_row(row: dict[str, Any]) -> dict[str, Any]:
    """Project a frozen task onto catalog keys without resolving live registries."""
    from nika.incident import join_failure_label

    data = row.copy()
    if data.keys() & {"problem", "problems"}:
        # These are the serialized field names in the immutable release files.
        if data.keys() & {"failure", "failures", "schedule"}:
            raise ValueError("Task and catalog failure fields cannot be mixed")
        if "problem" not in data:
            raise ValueError("Frozen catalog requires a failure label")
        data["failure"] = data.pop("problem")
        if "problems" in data:
            data["failures"] = data.pop("problems")
            if data["failure"] != join_failure_label(data["failures"]):
                raise ValueError(
                    "Catalog failure label conflicts with its failure list"
                )
        return data
    names, plan = resolve_incident(data)
    data["failure"] = join_failure_label(names)
    if names != [HEALTHY_FAILURE]:
        data["failures"] = names
    if plan:
        data["schedule"] = plan.case_value()
    data.setdefault("inject", {})
    return data


def read_benchmark_document(
    path: str | Path, *, sources: set[Path] | None = None
) -> dict[str, Any]:
    """Read a task, a list of task files or a catalog of inline rows."""
    path = Path(path).resolve()
    data = load_yaml(path.read_text(encoding="utf-8"))
    document = _expand_benchmark_document(data, path)
    if sources is not None:
        sources.add(path)
        sources.update(
            (path.parent / ref).resolve()
            for ref in data.get("cases", [])
            if isinstance(ref, str)
        )
    return document


def snapshot_benchmark_document(path: Path, *, release: str) -> bytes:
    """Embed task files and persist deployment defaults before pinning an engine."""
    path = path.resolve()
    content = path.read_bytes()
    data = load_yaml(content)
    document = _expand_benchmark_document(data, path)
    cases = [
        task_definition(normalize_benchmark_row(row, release=release))
        for row in document["cases"]
    ]
    document = {**document, "cases": cases}
    if document == data:
        return content
    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True).encode("utf-8")


def _expand_benchmark_document(data: object, path: Path) -> dict[str, Any]:
    """Resolve task references relative to the source document."""
    if not isinstance(data, dict):
        raise ValueError(f"Invalid benchmark YAML (expected a mapping): {path}")
    if "cases" not in data:
        if not isinstance(data.get("scenario"), str):
            raise ValueError(
                f"Invalid benchmark YAML (expected a task or top-level 'cases'): {path}"
            )
        return {"cases": [data]}
    cases = data["cases"]
    if not isinstance(cases, list):
        raise ValueError(f"Invalid benchmark YAML ('cases' must be a list): {path}")
    if misplaced := Task.model_fields.keys() & data.keys():
        raise ValueError(
            f"Define task fields inside each task: {sorted(misplaced)} ({path})"
        )
    if all(isinstance(row, dict) for row in cases):
        return data
    if not all(isinstance(row, str) and row.strip() for row in cases):
        raise ValueError(
            f"Benchmark 'cases' must contain only task file paths or only "
            f"inline tasks; mixed entries are unsupported: {path}"
        )
    expanded = []
    for idx, row in enumerate(cases):
        task_path = path.parent / row
        task = load_yaml(task_path.read_text(encoding="utf-8"))
        if (
            not isinstance(task, dict)
            or "cases" in task
            or not isinstance(task.get("scenario"), str)
        ):
            raise ValueError(
                f"Benchmark case {idx} must reference one complete task with "
                f"'scenario' at its root: {task_path}"
            )
        expanded.append(task)
    return {**data, "cases": expanded}


def load_benchmark_yaml(
    path: str | Path, *, release: str | None = None
) -> list[dict[str, Any]]:
    """Load benchmark cases from a YAML file.

    Accept one complete task or a list of complete task file paths::

        cases:
          - tasks/uplink.yaml

    A catalog stores inline task rows.

    ISP base cases carry ``igp`` / ``bgp_mode`` / ``rpki`` deploy options (topology
    is baked into the scenario ID). Named ISP specials omit protocol fields.
    Healthy (no-fault) cases use ``failure: healthy`` with an empty ``inject`` map.
    """
    return _task_rows(Path(path), read_benchmark_document(path), release)


def pinned_split(path: Path) -> tuple[str, str] | None:
    """Identify a file owned by a release engine from the adjacent manifest."""
    path = path.resolve()
    manifest = path.parent / "RELEASE.yaml"
    if manifest.is_file():
        metadata = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        if metadata.get("engine"):
            for split, item in metadata["splits"].items():
                if item["cases_file"] == path.name:
                    return metadata["version"], split
    return None


def _task_rows(path: Path, document: dict, release: str | None) -> list[dict[str, Any]]:
    cases = document["cases"]
    if release is None and pinned_split(path):
        return [frozen_catalog_row(row) for row in cases]
    normalized: list[dict[str, Any]] = []
    for idx, row in enumerate(cases):
        try:
            normalized.append(normalize_benchmark_row(row, release=release))
        except ValueError as exc:
            raise ValueError(f"Benchmark case {idx} ({path}): {exc}") from exc
    return normalized


# Deploy fields a candidate case or healthy variant may set.
_VARIANT_META = frozenset(("topo_size", *ISP_OPTION_KEYS, "telemetry", "traffic"))
_CASE_META = _VARIANT_META | {"inject", "root_causes"}
_PARALLEL_CATALOG_BYTES = 2 * 1024 * 1024


def _validate_candidate_causes(causes: list, fault_type: str) -> None:
    seen = set()
    for cause in causes:
        if (
            not isinstance(cause, dict)
            or cause.keys() != {"fault_type", "resource"}
            or cause["fault_type"] != fault_type
        ):
            raise ValueError(f"Expected fault_type {fault_type!r} and resource")
        resource_id = FaultResource.from_catalog(cause["resource"]).id
        if resource_id in seen:
            raise ValueError(f"Duplicate resource {resource_id}")
        seen.add(resource_id)


def candidate_file_parts(
    data: Any, path: str | Path
) -> tuple[str, str, list[dict[str, Any]]]:
    """Check the file shape without consulting the current scenario or failure registries."""
    if not isinstance(data, dict):
        raise ValueError(f"Invalid candidate file: {path}")
    scenario = data.get("scenario")
    if not isinstance(scenario, dict) or not scenario.get("name"):
        raise ValueError(f"Candidate file requires scenario.name: {path}")
    if ("failure" in data) == ("healthy" in data):
        raise ValueError(
            f"Candidate file requires one failure or healthy section: {path}"
        )
    scenario_name = str(scenario["name"])
    healthy = "healthy" in data
    if healthy:
        section = data["healthy"]
        if not isinstance(section, dict) or set(section) != {"variants"}:
            raise ValueError(f"Invalid healthy candidate section: {path}")
        items = section["variants"]
        if not isinstance(items, list) or not items:
            raise ValueError(f"Healthy candidate requires variants: {path}")
        fault_type = HEALTHY_FAILURE
        label, kind, allowed = "Healthy variant", "variant", _VARIANT_META
    else:
        section = data["failure"]
        if not isinstance(section, dict) or set(section) != {"fault_type", "cases"}:
            raise ValueError(f"Invalid failure candidate section: {path}")
        fault_type = str(section["fault_type"] or "")
        items = section["cases"]
        if not fault_type or not isinstance(items, list) or not items:
            raise ValueError(f"Failure candidate requires fault_type and cases: {path}")
        label, kind, allowed = "Failure case", "case", _CASE_META

    # Check the file shape before reporting task or identity errors.
    for index, item in enumerate(items):
        location = f"{label} {index} ({path})"
        if not isinstance(item, dict):
            raise ValueError(f"{location} must be a mapping")
        if not healthy:
            inject = item.get("inject")
            if not isinstance(inject, dict) or not inject:
                raise ValueError(f"{location} requires non-empty inject mapping")
            validate_inject_values(inject, location)
            causes = item.get("root_causes")
            if not isinstance(causes, list) or not causes:
                raise ValueError(f"{location} requires non-empty root_causes")
            try:
                _validate_candidate_causes(causes, fault_type)
            except ValueError as exc:
                raise ValueError(f"{location} invalid root cause: {exc}") from exc
        if unknown := item.keys() - allowed:
            raise ValueError(f"Unknown {kind} fields: {sorted(unknown)}")

    return scenario_name, fault_type, items


def _load_candidate_file(data: Any, path: str | Path) -> list[dict[str, Any]]:
    scenario_name, fault_type, items = candidate_file_parts(data, path)
    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in items:
        raw_row = {"scenario": scenario_name, "failure": fault_type, **item}
        try:
            normalized = normalize_benchmark_row(raw_row)
        except ValueError as exc:
            raise ValueError(f"Candidate row ({path}): {exc}") from exc
        option_id = benchmark_option_id(normalized)
        if option_id in seen_ids:
            raise ValueError(f"Duplicate candidate option {option_id!r}: {path}")
        seen_ids.add(option_id)
        normalized["candidate_option_id"] = option_id
        rows.append(normalized)
    return rows


def _read_candidate(path: Path, *, root: Path) -> list[dict[str, Any]]:
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Candidate file escapes pool directory: {path}")
    return _load_candidate_file(
        load_yaml(resolved.read_text(encoding="utf-8")), resolved
    )


def _candidate_batches(root: Path, files: list[Path]) -> Iterator[list[dict[str, Any]]]:
    read = partial(_read_candidate, root=root)
    # Small, filtered catalogs cost less to read than to start worker interpreters.
    if (
        len(files) > 1
        and sum(p.lstat().st_size for p in files) >= _PARALLEL_CATALOG_BYTES
    ):
        from multiprocessing import current_process

        from loky import ProcessPoolExecutor, cpu_count

        # Independent interpreters avoid forking live agents or rerunning the
        # caller's main module. Ordered map preserves the first failing file.
        workers = min(4, cpu_count(), len(files))
        if workers > 1 and not current_process().daemon:
            with ProcessPoolExecutor(max_workers=workers) as pool:
                yield from pool.map(read, files)
            return
    yield from map(read, files)


def load_candidate_catalog(
    path: str | Path,
    *,
    env: str | None = None,
    failure: str | None = None,
    task_id: str | None = None,
) -> list[dict[str, Any]]:
    """Validate and flatten matching candidate files under a pool directory."""
    pool_dir = Path(path)
    if not pool_dir.is_dir():
        raise ValueError(f"Candidate pool must be a directory: {path}")
    files = list(pool_dir.rglob("*.yaml"))
    if not files:
        raise ValueError(f"Candidate pool has no YAML files: {path}")
    # Generated catalogs use <scenario>/<failure>.yaml.
    if env:
        files = [p for p in files if p.parent.name == env]
    if failure:
        files = [p for p in files if p.stem == failure]
    if task_id:
        files = [
            p for p in files if task_id_matches_pair(task_id, p.parent.name, p.stem)
        ]
    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for batch in _candidate_batches(pool_dir.resolve(), sorted(files)):
        for row in batch:
            option_id = row["candidate_option_id"]
            if option_id in seen_ids:
                raise ValueError(f"Duplicate candidate option_id {option_id!r}")
            seen_ids.add(option_id)
            rows.append(row)
    return rows


def load_benchmark_input(path: str | Path) -> list[dict[str, Any]]:
    """Load a flat case matrix, a single candidate file, or a pool directory."""
    target = Path(path)
    if target.is_dir():
        return load_candidate_catalog(target)
    data = load_yaml(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid benchmark YAML (expected a mapping): {path}")
    if "candidate_files" in data:
        raise ValueError(
            f"candidate_files manifests are no longer supported; "
            f"pass a pool directory instead: {path}"
        )
    if (
        "cases" not in data
        and "scenario" in data
        and (isinstance(data.get("failure"), dict) or "healthy" in data)
    ):
        return _load_candidate_file(data, target)
    return _task_rows(target, _expand_benchmark_document(data, target), None)
