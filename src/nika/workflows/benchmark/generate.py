"""Generate the deterministic NIKA executable benchmark candidate catalog."""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from itertools import groupby
from pathlib import Path
from typing import Any, Iterable

import yaml

from nika.config import BENCHMARK_DIR
from nika.net_env.net_env_pool import (
    list_all_net_envs,
    scenario_baseline_traffic,
    scenario_device_profile_sizes,
    scenario_containerlab_device_profiles,
    scenario_device_profiles,
    scenario_fixed_topo_size,
    scenario_requires_topo_size,
    scenario_supported_backends,
)
from nika.problems.rca import UnresolvedRootCauseError
from nika.problems.rca.inventory import (
    snapshot_target_topology,
    load_offline_net_env,
)
from nika.problems.rca.materialize import ground_truth_for_case, group_occurrence
from nika.problems.rca.models import FaultResource
from nika.problems.combinations import get_combination, list_combinations
from nika.problems.registry import get_problem_class, list_avail_problem_instances
from nika.telemetry import TELEMETRY_KINDS, telemetry_field
from nika.traffic.profiles import traffic_field
from nika.problems.support.router_ops import unsupported_native_targets
from nika.workflows.benchmark.e2e_validation import containerlab_isp_supported
from nika.workflows.benchmark.healthy import HEALTHY_PROBLEM
from nika.problems.support.benchmark_targets import NoValidTargetError
from nika.workflows.benchmark.inject_enumerate import enumerate_inject_params
from nika.workflows.benchmark.inject_resolve import (
    UnsupportedNativeTargetError,
    validate_benchmark_case,
)
from nika.topology.catalog import isp_topology_size
from nika.workflows.benchmark.isp_options import (
    is_isp_base_topology,
    is_isp_named_special,
    isp_config_for_problem,
    isp_stack_for_backend,
    isp_topo_from_scenario,
)
from nika.workflows.benchmark.load_config import (
    CASE_PROFILE_FIELDS,
    combination_rows,
    normalize_benchmark_row,
)
from nika.workflows.benchmark.resume import benchmark_option_id

WORKING_DIRNAME = "working"
POOL_DIRNAME = "pool"


def default_pool_dir() -> Path:
    return BENCHMARK_DIR / WORKING_DIRNAME / POOL_DIRNAME


_PROFILE_FIELDS = (
    "topo_size",
    "igp",
    "bgp_mode",
    "rpki",
    "backend",
    "device_profile",
)
# Deployment options a case row may carry besides ``topo_size``. ISP rows use
# all of them; other environments with native router profiles carry only
# ``device_profile``, and their default (FRR) rows carry none.
_DEPLOY_OPTION_KEYS = ("igp", "bgp_mode", "rpki", "backend", "device_profile")
# Native router profiles boot licensed vendor images, one heavy lab at a time.
# The pool carries them only at the topology size their native runs cover
# (Ethernet ``topo_size`` or ISP topology tier), within the sizes the
# environment declares, so no candidate needs a large native lab.
NATIVE_PROFILE_BENCHMARK_SIZE = "s"
# Combination candidates run with every telemetry kind, so an agent can
# correlate the members' evidence across metrics, flows, and logs.
COMBINATION_TELEMETRY = telemetry_field(TELEMETRY_KINDS)
# Containerlab ISP rows run on SR Linux (the backend default) and on these.
CONTAINERLAB_ALTERNATE_PROFILES = ("sonic",)


def _topo_sizes_for_scenario(scenario: str) -> list[str]:
    return ["s", "m", "l"] if scenario_requires_topo_size(scenario) else [""]


def _fixed_or_empty_topo_size(scenario: str) -> str:
    return scenario_fixed_topo_size(scenario) or ""


def _profile_fields(
    topo_size: str, isp_options: dict[str, Any] | None
) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    if topo_size:
        fields["topo_size"] = topo_size
    if isp_options:
        fields.update(isp_options)
    return fields


def _variant_sort_key(variant: dict[str, Any]) -> tuple[str, ...]:
    size_order = {"": "0", "s": "1", "m": "2", "l": "3"}
    return (
        size_order.get(str(variant.get("topo_size") or ""), "9"),
        str(variant.get("igp") or ""),
        str(variant.get("bgp_mode") or ""),
        str(bool(variant.get("rpki", False))),
        str(variant.get("backend") or ""),
        str(variant.get("device_profile") or ""),
        json.dumps(variant.get("traffic") or {}, sort_keys=True),
    )


def _problem_catalog_backends(problem_cls: type) -> tuple[str, ...]:
    """Backends to expand in the ISP catalog.

    Undeclared ``supported_backends`` means Kathara-only for ISP expansion so
    undeclared SRL-incompatible faults are not duplicated onto Containerlab.
    """
    supported = getattr(problem_cls, "supported_backends", None)
    if supported is None:
        return ("kathara",)
    return tuple(str(item) for item in supported)


def native_benchmark_profiles(scenario: str, topo_size: str = "") -> list[str]:
    """Native router profiles the pool carries for one deployment size.

    ``topo_size`` is the Ethernet size; ISP base scenarios use their
    topology tier. Named ISP specials keep FRR (their overlays have no
    native rendering).
    """
    if is_isp_named_special(scenario):
        return []
    if is_isp_base_topology(scenario):
        topo_size = isp_topology_size(isp_topo_from_scenario(scenario))
    if topo_size != NATIVE_PROFILE_BENCHMARK_SIZE:
        return []
    return [
        profile
        for profile in scenario_device_profiles(scenario)
        if topo_size
        in (scenario_device_profile_sizes(scenario, profile) or (topo_size,))
    ]


def _isp_stack_variants(
    scenario: str, problem_cls: type | None
) -> list[dict[str, str]]:
    scenario_backends = set(scenario_supported_backends(scenario))
    if is_isp_named_special(scenario):
        if "kathara" not in scenario_backends:
            return []
        return [isp_stack_for_backend("kathara")]

    if problem_cls is None:
        problem_backends = {"kathara", "containerlab"}
    else:
        problem_backends = set(_problem_catalog_backends(problem_cls))
    allowed = scenario_backends & problem_backends
    variants: list[dict[str, str]] = []
    if "kathara" in allowed:
        variants.append(isp_stack_for_backend("kathara"))
        variants.extend(
            {"backend": "kathara", "device_profile": profile}
            for profile in native_benchmark_profiles(scenario)
        )
    if "containerlab" in scenario_backends:
        # A failure without declared backends still runs on Containerlab
        # platforms whose fault-operations provider implements it. Each
        # platform takes the graphs whose routers fit a host's memory.
        stacks = [
            isp_stack_for_backend("containerlab"),
            *(
                {"backend": "containerlab", "device_profile": profile}
                for profile in CONTAINERLAB_ALTERNATE_PROFILES
            ),
        ]
        variants.extend(
            stack
            for stack in stacks
            if containerlab_isp_supported(scenario, stack["device_profile"])
            and (
                "containerlab" in allowed
                or (
                    problem_cls is not None
                    and problem_cls.is_compatible(
                        scenario, stack["device_profile"], backend="containerlab"
                    )
                )
            )
        )
    if not variants and "kathara" in scenario_backends:
        variants.append(isp_stack_for_backend("kathara"))
    return variants


def _profile_variants(scenario: str, topo_size: str) -> list[dict[str, str] | None]:
    """Default deployment (``None``) plus each other router platform of a lab.

    Kathara labs add their native profiles; Containerlab-only labs add the
    platforms after their default one.
    """
    variants = [None] + [
        {"device_profile": profile}
        for profile in native_benchmark_profiles(scenario, topo_size)
    ]
    platforms = scenario_containerlab_device_profiles(scenario)
    # A second backend needs explicit rows for its default platform too.
    if "kathara" in scenario_supported_backends(scenario):
        variants.extend(
            {"backend": "containerlab", "device_profile": profile}
            for profile in platforms
        )
    else:
        variants.extend({"device_profile": profile} for profile in platforms[1:])
    return variants


def _offline_kwargs(isp_options: dict[str, Any] | None) -> dict[str, Any]:
    if not isp_options:
        return {}
    return {key: isp_options[key] for key in _DEPLOY_OPTION_KEYS if key in isp_options}


def _document_sort_key(document: dict[str, Any]) -> tuple[str, ...]:
    scenario = str(document["scenario"]["name"])
    if "failure" in document:
        return (scenario, "0", str(document["failure"]["fault_type"]))
    if "combination" in document:
        return (scenario, "1", str(document["combination"]["name"]))
    return (scenario, "2", "healthy")


def _normalized_inject(params: dict[str, Any]) -> dict[str, str]:
    return {str(key): str(value) for key, value in sorted(params.items())}


def _inject_key(params: dict[str, str]) -> str:
    return json.dumps(params, sort_keys=True, separators=(",", ":"))


def _option_id(
    *,
    scenario: str,
    topo_size: str,
    problem: str | None,
    inject: dict[str, str],
    isp_options: dict[str, Any] | None,
) -> str:
    row: dict[str, Any] = {
        "scenario": scenario,
        "topo_size": topo_size,
        "problem": problem or HEALTHY_PROBLEM,
        "inject": inject,
    }
    row.update(isp_options or {})
    return benchmark_option_id(row)


def _catalog_root_causes(
    root_causes: list[Any], *, fault_type: str
) -> list[dict[str, Any]]:
    catalog: list[dict[str, Any]] = []
    for root_cause in root_causes:
        resource = FaultResource.model_validate(root_cause.resource)
        entry = {
            "resource": resource.model_dump(
                mode="json", exclude_none=True, exclude={"id"}
            ),
            "fault_type": fault_type,
        }
        # Equivalent endpoints of one occurrence in a multi-fault task.
        if getattr(root_cause, "group_id", None):
            entry["group_id"] = root_cause.group_id
        catalog.append(entry)
    return catalog


def _compatible_with_any_deployment(problem_cls: type, scenario: str) -> bool:
    """Whether the failure runs on any declared deployment platform.

    Each deployment is checked again when its rows are expanded.
    """
    if problem_cls.is_compatible(scenario):
        return True
    platforms = scenario_containerlab_device_profiles(scenario)
    if is_isp_base_topology(scenario):
        platforms = tuple(
            profile
            for profile in CONTAINERLAB_ALTERNATE_PROFILES
            if containerlab_isp_supported(scenario, profile)
        )
    return any(
        problem_cls.is_compatible(scenario, profile)
        for profile in (*scenario_device_profiles(scenario), *platforms)
    )


def iter_failure_case_specs(
    *,
    include_benchmark_excluded: bool = False,
    env: str | None = None,
    failure: str | None = None,
) -> Iterable[tuple[str, str, str, dict[str, Any] | None]]:
    """Yield compatible deployment contexts, optionally including non-benchmark labs."""
    net_envs = list_all_net_envs()
    if env is not None:
        net_envs = {env: net_envs[env]} if env in net_envs else {}
    for problem, problem_cls in sorted(list_avail_problem_instances().items()):
        if failure is not None and failure != problem:
            continue
        # Combination members become tasks only through the tested catalog.
        if problem_cls.combination_only:
            continue
        problem_tags = set(problem_cls.TAGS)
        for scenario, scenario_spec in sorted(net_envs.items()):
            if scenario_spec.benchmark_excluded and not include_benchmark_excluded:
                continue
            if not _compatible_with_any_deployment(problem_cls, scenario):
                continue
            if is_isp_named_special(scenario):
                for stack in _isp_stack_variants(scenario, problem_cls):
                    yield (
                        problem,
                        scenario,
                        _fixed_or_empty_topo_size(scenario),
                        dict(stack),
                    )
                continue
            if is_isp_base_topology(scenario):
                protocol = isp_config_for_problem(problem, problem_tags)
                # RPKI profiles deploy only on named RPKI scenarios (above).
                if protocol["rpki"]:
                    continue
                for stack in _isp_stack_variants(scenario, problem_cls):
                    if not problem_cls.is_compatible(scenario, stack["device_profile"]):
                        continue
                    yield (
                        problem,
                        scenario,
                        _fixed_or_empty_topo_size(scenario),
                        {**protocol, **stack},
                    )
                continue
            for topo_size in _topo_sizes_for_scenario(scenario):
                for options in _profile_variants(scenario, topo_size):
                    profile = (options or {}).get("device_profile")
                    if problem_cls.is_compatible(
                        scenario, profile, backend=(options or {}).get("backend")
                    ):
                        yield problem, scenario, topo_size, options


def _root_cause_nodes(root_causes: list[dict[str, Any]]) -> list[str]:
    """Nodes whose own state a root cause names (node and interface resources).

    Link resources name a cable: the failure acts on the injected endpoint,
    which ``validate_benchmark_case`` already checks.
    """
    return [
        root_cause["resource"]["node"]
        for root_cause in root_causes
        if root_cause["resource"].get("node")
    ]


def _rejection(
    *,
    reason: str,
    problem: str,
    scenario: str,
    topo_size: str,
    inject: dict[str, str] | None,
    error: BaseException | str,
    isp_options: dict[str, Any] | None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "reason": reason,
        "problem": problem,
        "scenario": scenario,
        "topo_size": topo_size or None,
        "inject": inject or {},
        "error": str(error),
    }
    if isp_options:
        row.update(isp_options)
    return row


def _case_sort_key(case: dict[str, Any]) -> tuple[str, ...]:
    return _variant_sort_key(case) + (_inject_key(case["inject"]),)


def _deployment_key(spec):
    _, scenario, size, options = spec
    return scenario, size, tuple(sorted(_offline_kwargs(options).items()))


def iter_generated_failure_cases(specs):
    """Reuse one offline lab for all failures with identical deployment inputs."""
    for (scenario, size, options), group in groupby(
        sorted(specs, key=_deployment_key), key=_deployment_key
    ):
        net_env = load_offline_net_env(scenario, size, **dict(options))
        snapshot_target_topology(net_env)
        for problem, _, _, isp_options in group:
            cases, rejected = build_failure_cases(
                problem=problem,
                scenario=scenario,
                topo_size=size,
                isp_options=isp_options,
                net_env=net_env,
            )
            yield problem, scenario, size, cases, rejected


def build_failure_cases(
    *,
    problem: str,
    scenario: str,
    topo_size: str,
    isp_options: dict[str, Any] | None,
    net_env=None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Materialize legal injection targets and report rejected candidates offline."""
    collected: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    if net_env is None:
        net_env = load_offline_net_env(
            scenario, topo_size, **_offline_kwargs(isp_options)
        )
    traffic = traffic_field(
        get_problem_class(problem, scenario).TRAFFIC_PROFILE or net_env.BASELINE_TRAFFIC
    )
    try:
        enumerated = enumerate_inject_params(
            problem,
            scenario,
            topo_size,
            isp_options=isp_options,
            net_env=net_env,
        )
    except NoValidTargetError as exc:
        return [], [
            _rejection(
                reason="case_validation_failed",
                problem=problem,
                scenario=scenario,
                topo_size=topo_size,
                inject=None,
                error=exc,
                isp_options=isp_options,
            )
        ]
    except Exception as exc:
        raise RuntimeError(
            f"Cannot enumerate targets for {problem}/{scenario}/{topo_size or '-'}"
        ) from exc

    seen_inject: set[str] = set()
    seen_ids: set[str] = set()
    for raw in enumerated:
        inject = _normalized_inject(raw)
        inject_key = _inject_key(inject)
        if inject_key in seen_inject:
            rejected.append(
                _rejection(
                    reason="duplicate_normalized_target",
                    problem=problem,
                    scenario=scenario,
                    topo_size=topo_size,
                    inject=inject,
                    error="duplicate normalized inject parameters",
                    isp_options=isp_options,
                )
            )
            continue
        seen_inject.add(inject_key)
        try:
            validate_benchmark_case(
                scenario,
                problem,
                inject,
                topo_size,
                isp_options=isp_options,
                net_env=net_env,
            )
        except ValueError as exc:
            rejected.append(
                _rejection(
                    reason=(
                        "unsupported_device_profile"
                        if isinstance(exc, UnsupportedNativeTargetError)
                        else "case_validation_failed"
                    ),
                    problem=problem,
                    scenario=scenario,
                    topo_size=topo_size,
                    inject=inject,
                    error=exc,
                    isp_options=isp_options,
                )
            )
            continue
        try:
            truth = ground_truth_for_case(
                problem=problem,
                params=inject,
                scenario=scenario,
                topo_size=topo_size,
                net_env=net_env,
            )
            catalog_root_causes = _catalog_root_causes(
                truth.root_causes, fault_type=problem
            )
        except UnresolvedRootCauseError as exc:
            rejected.append(
                _rejection(
                    reason="ground_truth_unresolved",
                    problem=problem,
                    scenario=scenario,
                    topo_size=topo_size,
                    inject=inject,
                    error=exc,
                    isp_options=isp_options,
                )
            )
            continue
        except ValueError as exc:
            rejected.append(
                _rejection(
                    reason="prerequisite_not_satisfied",
                    problem=problem,
                    scenario=scenario,
                    topo_size=topo_size,
                    inject=inject,
                    error=exc,
                    isp_options=isp_options,
                )
            )
            continue
        unsupported = unsupported_native_targets(
            get_problem_class(problem, scenario),
            net_env,
            _root_cause_nodes(catalog_root_causes),
        )
        if unsupported:
            rejected.append(
                _rejection(
                    reason="unsupported_device_profile",
                    problem=problem,
                    scenario=scenario,
                    topo_size=topo_size,
                    inject=inject,
                    error=f"root cause on native routers {unsupported}",
                    isp_options=isp_options,
                )
            )
            continue
        option_id = _option_id(
            scenario=scenario,
            topo_size=topo_size,
            problem=problem,
            inject=inject,
            isp_options=isp_options,
        )
        if option_id in seen_ids:
            raise RuntimeError(
                f"Duplicate option_id {option_id} in {problem}/{scenario}/{topo_size or '-'}"
            )
        seen_ids.add(option_id)
        collected.append(
            {
                **_profile_fields(topo_size, isp_options),
                **traffic,
                "inject": inject,
                "root_causes": catalog_root_causes,
            }
        )

    if not collected:
        if not rejected:
            rejected.append(
                _rejection(
                    reason="invalid_target",
                    problem=problem,
                    scenario=scenario,
                    topo_size=topo_size,
                    inject=None,
                    error="semantic enumerator found no legal inject targets",
                    isp_options=isp_options,
                )
            )
        return [], rejected
    collected.sort(key=_case_sort_key)
    return collected, rejected


def _healthy_specs(
    failure_documents: Iterable[dict[str, Any]],
) -> Iterable[tuple[str, str, dict[str, Any] | None]]:
    seen: set[tuple[Any, ...]] = set()

    def _emit(
        scenario: str,
        topo_size: str,
        isp_options: dict[str, Any] | None,
    ) -> tuple[str, str, dict[str, Any] | None] | None:
        opts = dict(isp_options or {})
        # Healthy cases run the environment baseline, as failure cases do.
        opts.setdefault(
            "traffic",
            traffic_field(
                scenario_baseline_traffic(scenario, opts.get("device_profile"))
            )["traffic"],
        )
        isp_options = opts
        key = (
            scenario,
            topo_size,
            str(opts.get("igp") or ""),
            str(opts.get("bgp_mode") or ""),
            bool(opts.get("rpki", False)),
            str(opts.get("backend") or ""),
            str(opts.get("device_profile") or ""),
            json.dumps(opts.get("traffic") or {}, sort_keys=True),
        )
        if key in seen:
            return None
        seen.add(key)
        return scenario, topo_size, isp_options

    for scenario, scenario_spec in sorted(list_all_net_envs().items()):
        if scenario_spec.benchmark_excluded:
            continue
        if is_isp_base_topology(scenario):
            protocol = {"igp": "ospf", "bgp_mode": "ebgp", "rpki": False}
            for stack in _isp_stack_variants(scenario, None):
                spec = _emit(
                    scenario,
                    _fixed_or_empty_topo_size(scenario),
                    {**protocol, **stack},
                )
                if spec is not None:
                    yield spec
            continue
        if is_isp_named_special(scenario):
            for stack in _isp_stack_variants(scenario, None):
                spec = _emit(scenario, _fixed_or_empty_topo_size(scenario), dict(stack))
                if spec is not None:
                    yield spec
            continue
        for topo_size in _topo_sizes_for_scenario(scenario):
            for options in _profile_variants(scenario, topo_size):
                spec = _emit(scenario, topo_size, options)
                if spec is not None:
                    yield spec

    for document in sorted(failure_documents, key=_document_sort_key):
        scenario = str(document["scenario"]["name"])
        for case in document["failure"]["cases"]:
            topo_size = str(case.get("topo_size") or "")
            # A healthy variant per traffic profile the failures run with.
            isp_options = {
                key: case[key]
                for key in (*_DEPLOY_OPTION_KEYS, "traffic")
                if key in case
            } or None
            spec = _emit(scenario, topo_size, isp_options)
            if spec is not None:
                yield spec


def _document_option_ids(document: dict[str, Any]) -> list[str]:
    if "combination" in document:
        return [
            benchmark_option_id(normalize_benchmark_row(row))
            for row in combination_rows(
                document["scenario"]["name"], document["combination"]
            )
        ]
    if "failure" in document:
        ids: list[str] = []
        for case in document["failure"]["cases"]:
            row = {
                "scenario": document["scenario"]["name"],
                "problem": document["failure"]["fault_type"],
                "inject": case["inject"],
                **{key: case[key] for key in CASE_PROFILE_FIELDS if key in case},
            }
            ids.append(benchmark_option_id(row))
        return ids
    ids = []
    for variant in document["healthy"]["variants"]:
        row = {
            "scenario": document["scenario"]["name"],
            "problem": HEALTHY_PROBLEM,
            "inject": {},
            **{key: variant[key] for key in CASE_PROFILE_FIELDS if key in variant},
        }
        ids.append(benchmark_option_id(row))
    return ids


def _document_path(document: dict[str, Any]) -> Path:
    scenario = str(document["scenario"]["name"])
    if "combination" in document:
        name = document["combination"]["name"]
        return Path(scenario) / "combinations" / f"{name}.yaml"
    leaf = (
        f"{document['failure']['fault_type']}.yaml"
        if "failure" in document
        else "healthy.yaml"
    )
    return Path(scenario) / leaf


def build_candidate_catalog(
    *, validated_only: bool = False
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    failure_docs: dict[tuple[str, str], dict[str, Any]] = {}
    rejected: list[dict[str, Any]] = []
    all_ids: set[str] = set()
    validated = None
    if validated_only:
        from nika.problems.support.router_ops import router_platform_has_provider
        from nika.workflows.benchmark.profile_validation import validated_cells

        validated = validated_cells()

    for problem, scenario, topo_size, isp_options in iter_failure_case_specs():
        profile = (isp_options or {}).get("device_profile")
        if (
            validated is not None
            and router_platform_has_provider(profile)
            and _cell_key(scenario, profile, problem) not in validated
        ):
            continue
        cases, case_rejected = build_failure_cases(
            problem=problem,
            scenario=scenario,
            topo_size=topo_size,
            isp_options=isp_options,
        )
        rejected.extend(case_rejected)
        if not cases:
            continue
        key = (scenario, problem)
        document = failure_docs.get(key)
        if document is None:
            document = {
                "scenario": {"name": scenario},
                "failure": {"fault_type": problem, "cases": []},
            }
            failure_docs[key] = document
        document["failure"]["cases"].extend(cases)

    documents: list[dict[str, Any]] = []
    for document in failure_docs.values():
        document["failure"]["cases"].sort(key=_case_sort_key)
        for option_id in _document_option_ids(document):
            if option_id in all_ids:
                raise RuntimeError(f"Duplicate catalog option_id {option_id}")
            all_ids.add(option_id)
        documents.append(document)

    healthy_docs: dict[str, dict[str, Any]] = {}
    for scenario, topo_size, isp_options in _healthy_specs(failure_docs.values()):
        variant = _profile_fields(topo_size, isp_options)
        document = healthy_docs.get(scenario)
        if document is None:
            document = {
                "scenario": {"name": scenario},
                "healthy": {"variants": []},
            }
            healthy_docs[scenario] = document
        document["healthy"]["variants"].append(variant)

    for document in healthy_docs.values():
        document["healthy"]["variants"].sort(key=_variant_sort_key)
        for option_id in _document_option_ids(document):
            if option_id in all_ids:
                raise RuntimeError(f"Duplicate catalog option_id {option_id}")
            all_ids.add(option_id)
        documents.append(document)

    for document in build_combination_documents(rejected=rejected, validated=validated):
        for option_id in _document_option_ids(document):
            if option_id in all_ids:
                raise RuntimeError(f"Duplicate catalog option_id {option_id}")
            all_ids.add(option_id)
        documents.append(document)

    documents.sort(key=_document_sort_key)
    return documents, _build_report(documents, rejected)


def _materialize_target(
    *,
    problem: str,
    index: int,
    scenario: str,
    topo_size: str,
    isp_options: dict[str, Any] | None,
    net_env: Any,
    inject: dict[str, str],
) -> list[dict[str, Any]]:
    """Validate one placement of a multi-fault task and return its root causes.

    ``index`` is the placement's position, which keeps the equivalent
    endpoints of two placements of the same failure in separate groups.
    """
    validate_benchmark_case(
        scenario,
        problem,
        inject,
        topo_size,
        isp_options=isp_options,
        net_env=net_env,
        combined=True,
    )
    truth = ground_truth_for_case(
        problem=problem,
        params=inject,
        scenario=scenario,
        topo_size=topo_size,
        net_env=net_env,
    )
    causes = group_occurrence(get_problem_class(problem), truth.root_causes, index)
    return _catalog_root_causes(causes, fault_type=problem)


def _combination_traffic(failures: tuple[str, ...], net_env: Any) -> dict[str, Any]:
    """Use the one non-baseline traffic profile the failures need, if any."""
    profiles = {
        json.dumps(profile, sort_keys=True): profile
        for name in failures
        if (profile := get_problem_class(name).TRAFFIC_PROFILE)
    }
    if len(profiles) > 1:
        raise ValueError(f"{'+'.join(failures)} needs conflicting traffic profiles")
    profile = next(iter(profiles.values()), None)
    return traffic_field(profile or net_env.BASELINE_TRAFFIC)


def build_combination_documents(
    *,
    rejected: list[dict[str, Any]] | None = None,
    validated: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Materialize the tested multi-fault tasks of ``nika.problems.combinations``.

    A placement that misses its combination's declared topology precondition
    is reported in ``rejected`` and omitted. Any other validation failure is
    a catalog error. With ``validated``, native router profiles keep only
    tasks whose every member cell passed profile validation.
    """
    from nika.problems.support.router_ops import router_platform_has_provider
    from nika.validation.symptom.combinations import CHECKS

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for combination in list_combinations():
        for task, row in zip(combination.tasks, combination.rows(), strict=True):
            scenario = task["scenario"]
            topo_size = str(task.get("topo_size") or "")
            isp_options = {
                key: task[key] for key in _DEPLOY_OPTION_KEYS if key in task
            } or None
            profile = (isp_options or {}).get("device_profile")
            if (
                validated is not None
                and router_platform_has_provider(profile)
                and any(
                    _cell_key(scenario, profile, name) not in validated
                    for name in combination.failures
                )
            ):
                continue
            net_env = load_offline_net_env(
                scenario, topo_size, **_offline_kwargs(isp_options)
            )
            placement_valid = CHECKS[combination.name].placement_valid
            if placement_valid is not None and not placement_valid(
                net_env, task["inject"]
            ):
                if rejected is not None:
                    rejected.append(
                        _rejection(
                            reason="combination_topology_precondition",
                            problem="+".join(combination.failures),
                            scenario=scenario,
                            topo_size=topo_size,
                            inject=task["inject"],
                            error=(
                                f"{combination.name}: placement does not satisfy "
                                "the topology precondition"
                            ),
                            isp_options=isp_options,
                        )
                    )
                continue
            root_causes: list[dict[str, Any]] = []
            for index, (name, key) in enumerate(
                zip(combination.failures, combination.instance_keys, strict=True)
            ):
                try:
                    root_causes.extend(
                        _materialize_target(
                            problem=name,
                            index=index,
                            scenario=scenario,
                            topo_size=topo_size,
                            isp_options=isp_options,
                            net_env=net_env,
                            inject=_normalized_inject(task["inject"][key]),
                        )
                    )
                except (ValueError, UnresolvedRootCauseError) as exc:
                    raise RuntimeError(
                        f"Catalog task {combination.name} on {scenario} is invalid: "
                        f"{key}: {exc}"
                    ) from exc
            case = {
                **_profile_fields(topo_size, isp_options),
                **_combination_traffic(combination.failures, net_env),
                **COMBINATION_TELEMETRY,
            }
            if "schedule" in row:
                case["schedule"] = row["schedule"]
            else:
                case["inject"] = {
                    key: _normalized_inject(params)
                    for key, params in row["inject"].items()
                }
            case["root_causes"] = root_causes
            grouped[(scenario, combination.name)].append(case)
    return [
        {
            "scenario": {"name": scenario},
            "combination": {
                "name": name,
                "failures": list(get_combination(name).failures),
                "cases": sorted(cases, key=_combination_case_sort_key),
            },
        }
        for (scenario, name), cases in sorted(grouped.items())
    ]


def _combination_case_sort_key(case: dict[str, Any]) -> tuple[str, ...]:
    return _variant_sort_key(case) + (
        json.dumps(case.get("inject") or case.get("schedule"), sort_keys=True),
    )


def _build_report(
    documents: list[dict[str, Any]], rejected: list[dict[str, Any]]
) -> dict[str, Any]:
    failure_groups = [row for row in documents if "failure" in row]
    healthy = [row for row in documents if "healthy" in row]
    combination_options: Counter[str] = Counter()
    for document in documents:
        if "combination" in document:
            section = document["combination"]
            combination_options[section["name"]] += len(section["cases"])
    by_failure_scenarios: dict[str, set[str]] = defaultdict(set)
    by_failure_options: Counter[str] = Counter()
    by_scenario_scale: Counter[str] = Counter()
    for document in failure_groups:
        scenario = str(document["scenario"]["name"])
        problem = str(document["failure"]["fault_type"])
        cases = document["failure"]["cases"]
        by_failure_scenarios[problem].add(scenario)
        by_failure_options[problem] += len(cases)
        for case in cases:
            size = str(case.get("topo_size") or "-")
            by_scenario_scale[f"{scenario}/{size}"] += 1
    return {
        "summary": {
            "candidate_files": len(documents),
            "failure_candidate_files": len(failure_groups),
            "concrete_inject_options": sum(by_failure_options.values()),
            "failures": len(by_failure_options),
            "scenarios": len({str(row["scenario"]["name"]) for row in documents}),
            "healthy_candidate_files": len(healthy),
            "combination_options": sum(combination_options.values()),
            "validation_rejected_options": len(rejected),
        },
        "failure_scenario_counts": {
            problem: len(scenarios)
            for problem, scenarios in sorted(by_failure_scenarios.items())
        },
        "failure_option_counts": dict(sorted(by_failure_options.items())),
        "scenario_scale_option_counts": dict(sorted(by_scenario_scale.items())),
        "combination_option_counts": dict(sorted(combination_options.items())),
        "rejection_reason_counts": dict(
            sorted(Counter(row["reason"] for row in rejected).items())
        ),
        "rejected": rejected,
    }


def _print_report(report: dict[str, Any]) -> None:
    print("benchmark candidate catalog")
    for key, value in report["summary"].items():
        print(f"  {key}: {value}")
    print("failure scenario/options")
    for problem, options in report["failure_option_counts"].items():
        scenarios = report["failure_scenario_counts"][problem]
        print(f"  {problem}: scenarios={scenarios} options={options}")
    print("scenario/scale options")
    for key, count in report["scenario_scale_option_counts"].items():
        print(f"  {key}: {count}")
    if report["combination_option_counts"]:
        print("combination options")
        for name, count in report["combination_option_counts"].items():
            print(f"  {name}: {count}")
    if report["rejection_reason_counts"]:
        print("rejections")
        for reason, count in report["rejection_reason_counts"].items():
            print(f"  {reason}: {count}")


class _PlainDumper(yaml.Dumper):
    """Write a value shared by several cases in full at each case.

    Without it, YAML anchors (``&id001``) tie a case to the first case that
    holds the same object, and a reader of one case cannot see its values.
    """

    def ignore_aliases(self, data: Any) -> bool:
        return True


def _write_yaml_atomic(path: Path, payload: dict[str, Any]) -> None:
    tmp_path = path.with_name(f".{path.name}.tmp")
    tmp_path.write_text(
        yaml.dump(payload, Dumper=_PlainDumper, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    tmp_path.replace(path)


def _cell_key(scenario: str, profile: str, problem: str) -> str:
    from nika.workflows.benchmark.profile_validation import cell_environment, cell_key

    return cell_key(cell_environment(scenario), profile, problem)


def generate_candidate_catalog(
    *, out_path: Path | None = None, validated_only: bool = False
) -> tuple[Path, dict[str, Any]]:
    documents, report = build_candidate_catalog(validated_only=validated_only)
    catalog_dir = out_path or default_pool_dir()
    catalog_dir.mkdir(parents=True, exist_ok=True)
    expected_paths: set[Path] = set()
    for document in documents:
        relative_path = _document_path(document)
        path = catalog_dir / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_yaml_atomic(path, document)
        expected_paths.add(path)
    for path in catalog_dir.rglob("*.yaml"):
        if path not in expected_paths:
            path.unlink()
    for path in sorted(catalog_dir.rglob("*"), reverse=True):
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    _print_report(report)
    print(f"Wrote {catalog_dir}")
    return catalog_dir, report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help=f"Pool directory (default: {default_pool_dir()})",
    )
    args = parser.parse_args(argv)
    generate_candidate_catalog(out_path=args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
