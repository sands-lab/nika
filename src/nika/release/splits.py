"""Dev/Test isolation and coverage checks for new and published releases."""

from __future__ import annotations

from typing import Any

from nika.failures.rca.models import RootCause
from nika.incident import is_healthy_case, row_failures
from nika.net_env.isp.identity import is_isp_scenario, isp_topo_from_scenario
from nika.net_env.isp.profiles import default_device_profile
from nika.net_env.net_env_pool import (
    list_all_net_envs,
    resolve_scenario_backend,
    scenario_family,
)
from nika.release.candidate_context import (
    deployment_environment_key,
    normalize_topo_scale,
    selection_context_key,
)
from nika.release.errors import ReleaseError
from nika.task_identity import benchmark_row_fingerprint

REQUIRED_SPLIT_FAMILIES = frozenset(
    {
        "campus",
        "dc_clos",
        "enterprise_branch",
        "isp",
        "sdn",
        "p4",
        "kubernetes",
        "llm_serving",
        "srl_clos",
    }
)
REQUIRED_SPLIT_SCALES = frozenset({"s", "m", "l", "fixed"})
REQUIRED_SPLIT_BACKENDS = frozenset({"kathara", "containerlab"})


def _faults(rows: list[dict[str, Any]]) -> set[str]:
    return {
        name for row in rows for name in row_failures(row) if not is_healthy_case(name)
    }


def _fingerprints(cases: list[dict[str, Any]]) -> set[str]:
    return {benchmark_row_fingerprint(row) for row in cases}


def verify_dev_test_isolation(
    *,
    dev_cases: list[dict[str, Any]],
    test_cases: list[dict[str, Any]],
    require_unseen_networks: bool = True,
) -> None:
    """Ensure Dev/Test use the same taxonomy and disjoint deployment contexts."""
    if not dev_cases or not test_cases:
        raise ReleaseError("Both Dev and Test splits must be non-empty")
    dev_failures = {failure for row in dev_cases for failure in row_failures(row)}
    test_failures = {failure for row in test_cases for failure in row_failures(row)}
    if dev_failures != test_failures:
        only_dev = sorted(dev_failures - test_failures)
        only_test = sorted(test_failures - dev_failures)
        raise ReleaseError(
            f"Dev/Test failure sets differ; only_dev={only_dev}, only_test={only_test}"
        )
    exact_overlap = _fingerprints(dev_cases) & _fingerprints(test_cases)
    if exact_overlap:
        raise ReleaseError(
            f"Dev/Test exact isolation failed: {len(exact_overlap)} shared case(s)"
        )
    fixed_clusters = (
        {name for name, spec in list_all_net_envs().items() if spec.fixed_cluster}
        if require_unseen_networks
        else set()
    )

    def contexts(rows: list[dict[str, Any]]):
        return {
            selection_context_key(row)
            for row in rows
            if row["scenario"] not in fixed_clusters
        }

    context_overlap = contexts(dev_cases) & contexts(test_cases)
    if context_overlap:
        raise ReleaseError(
            "Dev/Test semantic isolation failed: "
            f"{len(context_overlap)} shared failure-context pair(s)"
        )
    if not require_unseen_networks:
        return

    def networks(rows: list[dict[str, Any]]) -> set[tuple[Any, ...]]:
        identities = set()
        for row in rows:
            scenario = row["scenario"]
            if is_isp_scenario(scenario):
                identities.add(("isp_graph", isp_topo_from_scenario(scenario)))
            elif scenario in fixed_clusters:
                if is_healthy_case(row["failure"]):
                    continue
                roots = row.get("root_causes") or []
                try:
                    if not roots:
                        raise ValueError("Missing root causes")
                    identities.update(
                        (scenario, RootCause.model_validate(rc).resource_id)
                        for rc in roots
                    )
                except ValueError as exc:
                    raise ReleaseError(
                        f"{scenario} requires resolved root_causes resources "
                        "to check Dev/Test component isolation"
                    ) from exc
            else:
                backend = resolve_scenario_backend(
                    scenario,
                    backend=row.get("backend"),
                    default_when_ambiguous="kathara",
                )
                identities.add(
                    deployment_environment_key(
                        {
                            **row,
                            "backend": backend,
                            "device_profile": row.get("device_profile")
                            or default_device_profile(backend),
                        }
                    )
                )
        return identities

    overlap = networks(dev_cases) & networks(test_cases)
    if overlap:
        raise ReleaseError(
            "Dev/Test network isolation failed: "
            f"{len(overlap)} shared variant(s), ISP graph(s), or cluster component(s)"
        )


def _split_coverage(rows: list[dict[str, Any]]) -> tuple[set[str], set[str], set[str]]:
    families: set[str] = set()
    scales: set[str] = set()
    backends: set[str] = set()
    for row in rows:
        scenario = str(row["scenario"])
        families.add(scenario_family(scenario))
        scales.add(normalize_topo_scale(row))
        backends.add(
            resolve_scenario_backend(
                scenario,
                backend=row.get("backend"),
                default_when_ambiguous="kathara",
            )
        )
    return families, scales, backends


def _benchmark_failures() -> set[str]:
    """Registered failures that some benchmark scenario can host.

    A failure that ``INCOMPATIBLE_SCENARIOS`` keeps off every scenario stays
    registered but cannot enter a split.
    """
    from nika.failures.registry import compatible_columns, failure_names

    return {name for name in failure_names() if compatible_columns(name)}


def _validate_release_splits(
    dev_cases: list[dict[str, Any]],
    test_cases: list[dict[str, Any]],
    *,
    expected_failures: set[str],
    frozen: bool = False,
) -> None:
    """Check split isolation and failure coverage.

    A new release must cover exactly ``expected_failures``. A frozen release
    keeps its failures while the registry grows, so it only needs every failure
    it lists to still be registered.
    """
    verify_dev_test_isolation(
        dev_cases=dev_cases,
        test_cases=test_cases,
        require_unseen_networks=not frozen,
    )
    failures = _faults(dev_cases)
    if frozen:
        unregistered = failures - expected_failures
        if unregistered:
            raise ReleaseError(
                f"Release lists unregistered failures: {sorted(unregistered)}"
            )
    elif failures != expected_failures:
        missing = sorted(expected_failures - failures)
        extra = sorted(failures - expected_failures)
        raise ReleaseError(
            f"Split failure coverage mismatch: missing={missing}, extra={extra}"
        )
    for name, rows in (("Dev", dev_cases), ("Test", test_cases)):
        families, scales, backends = _split_coverage(rows)
        for label, required, present in (
            ("scenario families", REQUIRED_SPLIT_FAMILIES, families),
            ("topology scales", REQUIRED_SPLIT_SCALES, scales),
            ("backends", REQUIRED_SPLIT_BACKENDS, backends),
        ):
            if missing := required - present:
                raise ReleaseError(f"{name} is missing {label}: {sorted(missing)}")
    test_main = [row for row in test_cases if row.get("slice") != "vendor_twin"]
    test_healthy = sum(is_healthy_case(row["failure"]) for row in test_main)
    test_ratio = test_healthy / len(test_main) if test_main else 0.0
    if not 0.10 <= test_ratio <= 0.20:
        raise ReleaseError(
            f"Test healthy ratio {test_ratio:.4f} is outside [0.10, 0.20]"
        )
    if not any(is_healthy_case(row["failure"]) for row in dev_cases):
        raise ReleaseError("Dev must contain healthy cases")
