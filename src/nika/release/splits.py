"""Dev/Test isolation and coverage checks for new and published releases."""

from __future__ import annotations

from typing import Any

from nika.failures.rca.models import RootCause
from nika.incident import is_healthy_case, nested_inject_map, row_failures
from nika.net_env.net_env_pool import (
    list_all_net_envs,
    resolve_scenario_backend,
    scenario_family,
)
from nika.platforms.registry import default_device_profile
from nika.release.candidate_context import (
    deployment_environment_key,
    normalize_topo_scale,
    selection_context_key,
)
from nika.release.errors import ReleaseError
from nika.release.network_identity import catalog_graph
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
            if (graph := catalog_graph(scenario)) is not None:
                identities.add(graph)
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
            f"{len(overlap)} shared variant(s), topology graph(s), or cluster component(s)"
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


def _verify_split_root_causes(rows: list[dict[str, Any]]) -> None:
    """Verify declared ``root_causes`` match materialized offline ground truth."""
    from nika.failures.rca.inventory import load_offline_net_env
    from nika.failures.rca.materialize import (
        assert_root_causes_match,
        combine_ground_truth,
        ground_truth_for_case,
    )
    from nika.failures.rca.models import UnresolvedRootCauseError
    from nika.net_env.deploy_options import DEPLOY_KEYS, parse_rpki

    env_cache: dict[tuple[Any, ...], Any] = {}

    def offline_env(row: dict[str, Any]):
        scenario = str(row["scenario"])
        topo_size = str(row.get("topo_size") or "")
        deploy_kwargs: dict[str, Any] = {}
        for key in DEPLOY_KEYS:
            value = row.get(key)
            if value in (None, "", "-"):
                continue
            if key == "rpki":
                deploy_kwargs[key] = parse_rpki(value)
            else:
                deploy_kwargs[key] = str(value)
        cache_key = (scenario, topo_size, *sorted(deploy_kwargs.items()))
        if cache_key not in env_cache:
            env_cache[cache_key] = load_offline_net_env(
                scenario, topo_size, **deploy_kwargs
            )
        return env_cache[cache_key], topo_size

    for row in rows:
        scenario = str(row["scenario"])
        failure_label = str(row.get("failure") or "")
        if row.get("schedule") is not None:
            from nika.schedule import Schedule

            plan = Schedule.model_validate(row["schedule"])
            checked_events = [
                event
                for event in plan.events
                if event.failure and event.root_causes is not None
            ]
            if not checked_events:
                continue
            env, topo_size = offline_env(row)
            for event in checked_events:
                assert event.failure is not None
                assert event.root_causes is not None
                try:
                    truth = ground_truth_for_case(
                        failure=event.failure,
                        params=event.inject,
                        scenario=scenario,
                        topo_size=topo_size,
                        net_env=env,
                    )
                    assert_root_causes_match(truth, event.root_causes)
                except (ValueError, UnresolvedRootCauseError) as exc:
                    raise ReleaseError(f"{scenario}/{event.failure}: {exc}") from exc
            continue
        if is_healthy_case(failure_label):
            if row.get("root_causes"):
                raise ReleaseError(
                    f"{scenario}/{failure_label}: healthy case must not declare root_causes"
                )
            continue
        if "root_causes" not in row or row["root_causes"] is None:
            continue
        failures = row_failures(row)
        try:
            env, topo_size = offline_env(row)
            if len(failures) > 1:
                inject_map = nested_inject_map(row)
                truth = combine_ground_truth(
                    ground_truth_for_case(
                        failure=member,
                        params=inject_map[member],
                        scenario=scenario,
                        topo_size=topo_size,
                        net_env=env,
                    )
                    for member in failures
                )
            else:
                truth = ground_truth_for_case(
                    failure=failures[0],
                    params=dict(row.get("inject") or {}),
                    scenario=scenario,
                    topo_size=topo_size,
                    net_env=env,
                )
            assert_root_causes_match(truth, row["root_causes"])
        except (ValueError, UnresolvedRootCauseError) as exc:
            raise ReleaseError(f"{scenario}/{failure_label}: {exc}") from exc


def _verify_telemetry_symmetry(rows: list[dict[str, Any]]) -> None:
    """Reject splits where healthy and fault tasks on the same scenario disagree on telemetry."""
    from nika.telemetry import normalize_telemetry

    by_scenario: dict[str, dict[str, set[tuple[str, ...]]]] = {}
    for row in rows:
        scenario = str(row["scenario"])
        kind = "healthy" if is_healthy_case(str(row.get("failure") or "")) else "fault"
        by_scenario.setdefault(scenario, {"healthy": set(), "fault": set()})[kind].add(
            normalize_telemetry(row.get("telemetry"))
        )
    mismatches = sorted(
        scenario
        for scenario, kinds in by_scenario.items()
        if kinds["healthy"] and kinds["fault"] and kinds["healthy"] != kinds["fault"]
    )
    if mismatches:
        raise ReleaseError(
            "Healthy and fault tasks disagree on telemetry for scenario(s): "
            f"{mismatches}"
        )


def _validate_release_splits(
    dev_cases: list[dict[str, Any]],
    test_cases: list[dict[str, Any]],
    *,
    expected_failures: set[str],
    frozen: bool = False,
    require_unseen_networks: bool | None = None,
) -> None:
    """Check split isolation and failure coverage.

    A new release must cover exactly ``expected_failures``. A frozen release
    keeps its failures while the registry grows, so it only needs every failure
    it lists to still be registered.
    """
    unseen_networks = (
        not frozen if require_unseen_networks is None else require_unseen_networks
    )
    verify_dev_test_isolation(
        dev_cases=dev_cases,
        test_cases=test_cases,
        require_unseen_networks=unseen_networks,
    )
    _verify_telemetry_symmetry(dev_cases + test_cases)
    if not frozen:
        _verify_split_root_causes(dev_cases + test_cases)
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
