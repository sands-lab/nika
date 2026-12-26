"""Generate the deterministic NIKA executable benchmark candidate catalog."""

from __future__ import annotations

import argparse
import json
import os
import stat
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import yaml

from nika.agents.oracle.plan import fault_playbook
from nika.config import BENCHMARK_POOL_DIR
from nika.failures.rca import UnresolvedRootCauseError
from nika.failures.rca.inventory import (
    load_offline_net_env,
    snapshot_target_topology,
)
from nika.failures.rca.materialize import offline_failure
from nika.failures.registry import failure_classes, get_failure_class
from nika.failures.support.benchmark_targets import NoValidTargetError
from nika.incident import HEALTHY_FAILURE
from nika.net_env.deploy_options import OPTION_KEYS
from nika.net_env.net_env_pool import (
    list_all_net_envs,
    scenario_baseline_traffic,
    scenario_device_profile_sizes,
    scenario_device_profiles,
    scenario_environment,
    scenario_fixed_topo_size,
)
from nika.net_env.scenario import NetEnvSpec
from nika.platforms.fault_ops import unsupported_native_targets
from nika.release.load_config import candidate_file_parts
from nika.runtime.base import RuntimeCapabilityError
from nika.task_identity import (
    benchmark_option_id,
    task_id_matches_pair,
)
from nika.traffic.profiles import traffic_field
from nika.utils.session_artifacts import is_artifact_id
from nika.utils.yaml_io import load_yaml, write_text_atomic
from nika.workflows.benchmark.inject_enumerate import enumerate_inject_params
from nika.workflows.benchmark.inject_resolve import (
    TargetInventory,
    UnsupportedNativeTargetError,
    validate_benchmark_case,
)

FailureCaseSpec = tuple[str, str, str, dict[str, Any] | None]

# Native router profiles boot licensed vendor images, one heavy lab at a time.
# The pool carries them only at the topology size their native runs cover
# (Ethernet ``topo_size`` or ISP topology tier), within the sizes the
# environment declares, so no candidate needs a large native lab.
NATIVE_PROFILE_BENCHMARK_SIZE = "s"


def _profile_fields(
    topo_size: str, deploy_options: dict[str, Any] | None
) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    if topo_size:
        fields["topo_size"] = topo_size
    if deploy_options:
        fields.update(deploy_options)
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


def native_benchmark_profiles(scenario: str, topo_size: str = "") -> list[str]:
    """Native router profiles the pool carries for a fixed or selectable size."""
    topo_size = scenario_fixed_topo_size(scenario) or topo_size
    if topo_size != NATIVE_PROFILE_BENCHMARK_SIZE:
        return []
    return [
        profile
        for profile in scenario_device_profiles(scenario)
        if topo_size
        in (scenario_device_profile_sizes(scenario, profile) or (topo_size,))
    ]


def _deployments(
    spec: NetEnvSpec, failure_cls: type | None = None
) -> Iterable[tuple[str, dict[str, Any] | None]]:
    """Expand one scenario for a failure or its healthy baseline."""
    if failure_cls is not None and not failure_cls.is_compatible(spec.lab_name):
        if not any(
            failure_cls.is_compatible(spec.lab_name, profile)
            for profile in spec.benchmark_platforms()
        ):
            return
    sizes = (
        spec.topo_size
        if isinstance(spec.topo_size, list)
        else (scenario_fixed_topo_size(spec.lab_name) or "",)
    )
    for size in sizes:
        profiles = native_benchmark_profiles(spec.lab_name, size)
        for options in spec.benchmark_variants(failure_cls, profiles):
            yield size, options


def _offline_kwargs(deploy_options: dict[str, Any] | None) -> dict[str, Any]:
    if not deploy_options:
        return {}
    return {key: deploy_options[key] for key in OPTION_KEYS if key in deploy_options}


def _document_sort_key(document: dict[str, Any]) -> tuple[str, ...]:
    scenario = str(document["scenario"]["name"])
    if "failure" in document:
        return (scenario, "0", str(document["failure"]["fault_type"]))
    return (scenario, "1", "healthy")


def _normalized_inject(params: dict[str, Any]) -> dict[str, str]:
    return {str(key): str(value) for key, value in sorted(params.items())}


def _inject_key(params: dict[str, str]) -> str:
    return json.dumps(params, sort_keys=True, separators=(",", ":"))


def _catalog_root_causes(
    root_causes: list[Any], *, fault_type: str
) -> list[dict[str, Any]]:
    catalog: list[dict[str, Any]] = []
    for root_cause in root_causes:
        catalog.append(
            {
                "resource": root_cause.resource.model_dump(
                    mode="json", exclude_none=True, exclude={"id"}
                ),
                "fault_type": fault_type,
            }
        )
    return catalog


def iter_failure_case_specs(
    *,
    include_benchmark_excluded: bool = False,
    env: str | None = None,
    failure: str | None = None,
    task_id: str | None = None,
) -> Iterable[FailureCaseSpec]:
    """Yield compatible deployment contexts, optionally including non-benchmark labs."""
    net_envs = list_all_net_envs()
    if env:
        net_envs = {env: net_envs[env]} if env in net_envs else {}
    for failure_id, failure_cls in sorted(failure_classes().items()):
        if failure and failure != failure_id:
            continue
        for scenario, scenario_spec in sorted(net_envs.items()):
            if task_id and not task_id_matches_pair(task_id, scenario, failure_id):
                continue
            if scenario_spec.benchmark_excluded and not include_benchmark_excluded:
                continue
            for topo_size, options in _deployments(scenario_spec, failure_cls):
                yield failure_id, scenario, topo_size, options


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


def _case_sort_key(case: dict[str, Any]) -> tuple[str, ...]:
    return _variant_sort_key(case) + (_inject_key(case["inject"]),)


def _generated_batches(
    specs: Iterable[FailureCaseSpec], option_ids: set[str] | None = None
):
    """Group targets by deployment but retain declaration order for the report."""
    groups = defaultdict(list)
    for index, (failure, scenario, size, options) in enumerate(specs):
        key = scenario, size, tuple(sorted(_offline_kwargs(options).items()))
        groups[key].append((index, failure, options))
    for (scenario, size, options), group in sorted(groups.items()):
        net_env = load_offline_net_env(scenario, size, **dict(options))
        snapshot_target_topology(net_env)
        inventory = TargetInventory(net_env)
        for index, failure, deploy_options in group:
            cases, rejected = build_failure_cases(
                failure=failure,
                scenario=scenario,
                topo_size=size,
                deploy_options=deploy_options,
                inventory=inventory,
                option_ids=option_ids,
            )
            yield index, (failure, scenario, size, cases, rejected)


def iter_generated_failure_cases(specs: Iterable[FailureCaseSpec]):
    """Stream completed batches for on-demand lookups without building a catalog."""
    for _, batch in _generated_batches(specs):
        yield batch


def _check_option_id(
    seen: set[str], scenario: str, failure: str, case: dict[str, Any]
) -> None:
    option_id = benchmark_option_id({"scenario": scenario, "failure": failure, **case})
    if option_id in seen:
        raise RuntimeError(f"Duplicate catalog option_id {option_id}")
    seen.add(option_id)


def build_failure_cases(
    *,
    failure: str,
    scenario: str,
    topo_size: str,
    deploy_options: dict[str, Any] | None,
    inventory: TargetInventory | None = None,
    option_ids: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Materialize legal injection targets and report rejected candidates offline."""
    collected: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    def reject(reason: str, error: Exception | str, inject=None) -> None:
        rejected.append(
            {
                "reason": reason,
                "failure": failure,
                "scenario": scenario,
                "topo_size": topo_size or None,
                "inject": inject or {},
                "error": str(error),
                **(deploy_options or {}),
            }
        )

    if inventory is None:
        inventory = TargetInventory(
            load_offline_net_env(scenario, topo_size, **_offline_kwargs(deploy_options))
        )
    net_env = inventory.net_env
    failure_cls = get_failure_class(failure)
    if failure_cls is None:
        raise ValueError(f"Unknown failure: {failure}")
    profile = _profile_fields(topo_size, deploy_options)
    profile.update(
        traffic_field(failure_cls.TRAFFIC_PROFILE or net_env.BASELINE_TRAFFIC)
    )
    try:
        enumerated = enumerate_inject_params(
            failure,
            scenario,
            topo_size,
            deploy_options=deploy_options,
            net_env=net_env,
        )
    except NoValidTargetError as exc:
        reject("case_validation_failed", exc)
        return collected, rejected
    except Exception as exc:
        raise RuntimeError(
            f"Cannot enumerate targets for {failure}/{scenario}/{topo_size or '-'}"
        ) from exc

    if option_ids is None:
        option_ids = set()
    seen_inject = set()
    for raw in enumerated:
        inject = _normalized_inject(raw)
        key = tuple(inject.items())
        if key in seen_inject:
            reject(
                "duplicate_normalized_target",
                "duplicate normalized inject parameters",
                inject,
            )
            continue
        seen_inject.add(key)
        try:
            validate_benchmark_case(
                scenario,
                failure,
                inject,
                topo_size,
                deploy_options=deploy_options,
                inventory=inventory,
            )
        except UnsupportedNativeTargetError as exc:
            reject("unsupported_device_profile", exc, inject)
            continue
        except ValueError as exc:
            reject("case_validation_failed", exc, inject)
            continue
        try:
            instance = offline_failure(
                failure=failure,
                params=inject,
                scenario=scenario,
                topo_size=topo_size,
                net_env=net_env,
            )
            catalog_root_causes = _catalog_root_causes(
                instance.get_ground_truth().root_causes, fault_type=failure
            )
        except UnresolvedRootCauseError as exc:
            reject("ground_truth_unresolved", exc, inject)
            continue
        except ValueError as exc:
            reject("prerequisite_not_satisfied", exc, inject)
            continue
        unsupported = unsupported_native_targets(
            failure_cls, net_env, _root_cause_nodes(catalog_root_causes)
        )
        if unsupported:
            reject(
                "unsupported_device_profile",
                f"root cause on native routers {unsupported}",
                inject,
            )
            continue
        try:
            fault_playbook(instance, instance.parse_params(inject))
        except (ValueError, RuntimeCapabilityError) as exc:
            reject("no_reference_diagnosis", exc, inject)
            continue
        case = {**profile, "inject": inject, "root_causes": catalog_root_causes}
        _check_option_id(option_ids, scenario, failure, case)
        collected.append(case)

    if not collected and not rejected:
        reject("invalid_target", "semantic enumerator found no legal inject targets")
    collected.sort(key=lambda case: _inject_key(case["inject"]))
    return collected, rejected


def _healthy_specs(
    failure_documents: Iterable[dict[str, Any]],
) -> Iterable[tuple[str, str, dict[str, Any] | None]]:
    seen: set[tuple[Any, ...]] = set()

    def _emit(
        scenario: str,
        topo_size: str,
        deploy_options: dict[str, Any] | None,
    ) -> tuple[str, str, dict[str, Any] | None] | None:
        opts = dict(deploy_options or {})
        # Healthy cases run the environment baseline, as failure cases do.
        if "traffic" not in opts:
            opts.update(
                traffic_field(
                    scenario_baseline_traffic(scenario, opts.get("device_profile"))
                )
            )
        key = (scenario, topo_size, *_variant_sort_key(opts))
        if key in seen:
            return None
        seen.add(key)
        return scenario, topo_size, opts

    for scenario, scenario_spec in sorted(list_all_net_envs().items()):
        if scenario_spec.benchmark_excluded:
            continue
        for topo_size, options in _deployments(scenario_spec):
            spec = _emit(scenario, topo_size, options)
            if spec is not None:
                yield spec

    for document in sorted(failure_documents, key=_document_sort_key):
        scenario = str(document["scenario"]["name"])
        for case in document["failure"]["cases"]:
            topo_size = str(case.get("topo_size") or "")
            # A healthy variant per traffic profile the failures run with.
            deploy_options = {
                key: case[key] for key in (*OPTION_KEYS, "traffic") if key in case
            } or None
            spec = _emit(scenario, topo_size, deploy_options)
            if spec is not None:
                yield spec


def _validated_specs(specs: Iterable[FailureCaseSpec]) -> Iterable[FailureCaseSpec]:
    from nika.platforms.fault_ops import router_platform_has_provider
    from nika.workflows.benchmark.profile_validation import (
        cell_key,
        validated_cells,
    )

    validated = validated_cells()
    for spec in specs:
        failure, scenario, _, options = spec
        profile = (options or {}).get("device_profile")
        if (
            profile is None
            or not router_platform_has_provider(profile)
            or cell_key(scenario_environment(scenario), profile, failure) in validated
        ):
            yield spec


def build_candidate_catalog(
    *, validated_only: bool = False
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    specs = iter_failure_case_specs()
    if validated_only:
        specs = _validated_specs(specs)

    option_ids: set[str] = set()
    rejected: list[dict[str, Any]] = []
    failures = defaultdict(list)
    batches = _generated_batches(specs, option_ids)
    for _, (failure, scenario, _, cases, invalid) in sorted(batches):
        rejected.extend(invalid)
        if cases:
            failures[scenario, failure].extend(cases)

    documents = [
        {
            "scenario": {"name": scenario},
            "failure": {
                "fault_type": failure,
                "cases": sorted(cases, key=_case_sort_key),
            },
        }
        for (scenario, failure), cases in failures.items()
    ]
    healthy = defaultdict(list)
    for scenario, size, options in _healthy_specs(documents):
        variant = _profile_fields(size, options)
        _check_option_id(option_ids, scenario, HEALTHY_FAILURE, variant)
        healthy[scenario].append(variant)
    documents.extend(
        {
            "scenario": {"name": scenario},
            "healthy": {"variants": sorted(variants, key=_variant_sort_key)},
        }
        for scenario, variants in healthy.items()
    )

    documents.sort(key=_document_sort_key)
    return documents, _build_report(documents, rejected)


def _build_report(
    documents: list[dict[str, Any]], rejected: list[dict[str, Any]]
) -> dict[str, Any]:
    failure_groups = [row for row in documents if "failure" in row]
    healthy = [row for row in documents if "healthy" in row]
    by_failure_scenarios: dict[str, set[str]] = defaultdict(set)
    by_failure_options: Counter[str] = Counter()
    by_scenario_scale: Counter[str] = Counter()
    for document in failure_groups:
        scenario = str(document["scenario"]["name"])
        failure = str(document["failure"]["fault_type"])
        cases = document["failure"]["cases"]
        by_failure_scenarios[failure].add(scenario)
        by_failure_options[failure] += len(cases)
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
            "validation_rejected_options": len(rejected),
        },
        "failure_scenario_counts": {
            failure: len(scenarios)
            for failure, scenarios in sorted(by_failure_scenarios.items())
        },
        "failure_option_counts": dict(sorted(by_failure_options.items())),
        "scenario_scale_option_counts": dict(sorted(by_scenario_scale.items())),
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
    for failure, options in report["failure_option_counts"].items():
        scenarios = report["failure_scenario_counts"][failure]
        print(f"  {failure}: scenarios={scenarios} options={options}")
    print("scenario/scale options")
    for key, count in report["scenario_scale_option_counts"].items():
        print(f"  {key}: {count}")
    if report["rejection_reason_counts"]:
        print("rejections")
        for reason, count in report["rejection_reason_counts"].items():
            print(f"  {reason}: {count}")


class _NoAliases:
    """Write a value shared by several cases in full at each case.

    Without it, YAML anchors (``&id001``) tie a case to the first case that
    holds the same object, and a reader of one case cannot see its values.
    """

    def ignore_aliases(self, data: Any) -> bool:
        return True


if hasattr(yaml, "CSafeDumper"):

    class _PlainCDumper(_NoAliases, yaml.CSafeDumper):
        pass

    _PlainDumper = _PlainCDumper
else:

    class _PlainPyDumper(_NoAliases, yaml.SafeDumper):
        pass

    _PlainDumper = _PlainPyDumper


def _document_path(document: dict[str, Any], source: Path) -> Path:
    """Only generated candidate documents own a slot in the output tree."""
    scenario, failure, _ = candidate_file_parts(document, source)
    section = "healthy" if failure == HEALTHY_FAILURE else "failure"
    if (
        not is_artifact_id(scenario)
        or not is_artifact_id(failure)
        or set(document) != {"scenario", section}
        or document["scenario"] != {"name": scenario}
        or (section == "failure" and document[section]["fault_type"] != failure)
    ):
        raise ValueError(f"Unexpected candidate metadata: {source}")
    return Path(scenario) / f"{failure}.yaml"


def _check_pool(root: Path, output: dict[Path, str]) -> dict[Path, os.stat_result]:
    """Check every destination, drop unchanged writes, and remember owned files."""
    for path in (*reversed(root.absolute().parents), root):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError(f"Expected an unlinked pool directory: {path}")
    existing = {}
    if not root.exists():
        return existing

    def fail(error: OSError) -> None:
        raise ValueError(f"Cannot inspect candidate pool: {error.filename}") from error

    for folder, directories, files in root.walk(on_error=fail):
        for name in (*directories, *files):
            path = folder / name
            if path.is_symlink():
                raise ValueError(f"Refusing link in candidate pool: {path}")
            if path.suffix.lower() not in {".yaml", ".yml"}:
                continue
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Expected a regular file")
                raw = path.read_bytes()
                if path in output and raw == output[path].encode("utf-8"):
                    del output[path]
                    continue
                # A retired scenario or fault need no longer be registered.
                document = load_yaml(raw)
                if path != root / _document_path(document, path):
                    raise ValueError("Mismatched candidate path")
            except (
                OSError,
                ValueError,
                TypeError,
                OverflowError,
                RecursionError,
                yaml.YAMLError,
            ) as error:
                raise ValueError(
                    f"Refusing to overwrite unrelated or invalid candidate: {path}"
                ) from error
            existing[path] = info
    return existing


def generate_candidate_catalog(
    *, out_path: Path | None = None, validated_only: bool = False
) -> tuple[Path, dict[str, Any]]:
    catalog_dir = out_path or BENCHMARK_POOL_DIR
    documents, report = build_candidate_catalog(validated_only=validated_only)
    output = {}
    for document in documents:
        path = catalog_dir / _document_path(document, catalog_dir)
        if path in output or (path.parent.exists() and not path.parent.is_dir()):
            raise ValueError(f"Conflicting candidate path: {path}")
        output[path] = yaml.dump(
            document, Dumper=_PlainDumper, sort_keys=False, allow_unicode=True
        )
    existing = _check_pool(catalog_dir, output)
    catalog_dir.mkdir(parents=True, exist_ok=True)

    parents = (*reversed(catalog_dir.absolute().parents), catalog_dir)

    def check_unchanged(path: Path) -> None:
        if any(parent.is_symlink() for parent in (*parents, path.parent)):
            raise ValueError(f"Refusing link in candidate path: {path}")
        before = existing.get(path)
        try:
            current = path.lstat()
        except FileNotFoundError:
            if before is None:
                return
        else:
            if (
                before
                and os.path.samestat(before, current)
                and before.st_ctime_ns == current.st_ctime_ns
            ):
                return
        raise ValueError(f"Candidate path changed during generation: {path}")

    for path, text in output.items():
        check_unchanged(path)
        path.parent.mkdir(exist_ok=True)
        write_text_atomic(path, text)
    for path in existing.keys() - output.keys():
        check_unchanged(path)
        path.unlink()
    _print_report(report)
    print(f"Wrote {catalog_dir}")
    return catalog_dir, report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help=f"Pool directory (default: {BENCHMARK_POOL_DIR})",
    )
    args = parser.parse_args(argv)
    generate_candidate_catalog(out_path=args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
