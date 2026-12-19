"""Validate the candidate's stored configurations and declared static requirements."""

import argparse
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
import multiprocessing
from collections import defaultdict
from contextlib import redirect_stderr
from functools import cache, partial
from io import StringIO
from pathlib import Path

import typer

from nika.cli.commands.env import env_render
from nika.net_env.contract import ValidationContract
from nika.net_env.isp.identity import is_isp_scenario
from nika.net_env.synthesis.rendered import stores_configs
from nika.problems.rca.inventory import load_offline_net_env
from nika.problems.rca.materialize import (
    assert_root_causes_match,
    ground_truth_for_case,
    ground_truth_for_multi_case,
)
from nika.problems.rca.models import ProblemGroundTruth
from nika.utils.session_artifacts import write_json_atomic
from nika.workflows.benchmark.admission_receipt import case_id
from nika.workflows.benchmark.healthy import is_healthy_case
from nika.workflows.benchmark.inject_resolve import (
    _load_inventory,
    validate_benchmark_case,
)
from nika.workflows.benchmark.multi_fault import nested_inject_map, row_problems
from nika.workflows.benchmark.release import read_git_commit
from nika.workflows.validation.impact import assess_fault_impact
from nika.workflows.validation.scenario import validate_scenario_design
from scripts.release_admission.environment import deployment_options
from scripts.release_admission.provenance import evidence_digest


def design_spec(env, row):
    from nika.net_env.clos.design import ClosFabricModel
    from nika.workflows.validation.benchmark_routing import (
        build_benchmark_isp_experiment,
    )
    from nika.workflows.validation.clos import build_routing_clos_experiment
    from nika.workflows.validation.direct_bgp import build_direct_bgp_experiment
    from nika.workflows.validation.forwarding import (
        GatewayFabricModel,
        OpenFlowClos,
        P4Clos,
        build_forwarding_experiment,
    )

    scenario = row["scenario"]
    if is_isp_scenario(scenario):
        options = {
            k: getattr(env, k)
            for k in ("igp", "bgp_mode", "rpki", "backend", "device_profile")
        }
        problems = row_problems(row)
        if len(problems) > 1:
            inject_map = nested_inject_map(row)
            cases = [
                {**row, "problem": member, "inject": inject_map[member]}
                for member in problems
                if options["device_profile"] not in {"routeros", "iosxr"}
                or member == "link_down"
            ]
        else:
            cases = (
                [row]
                if options["device_profile"] not in {"routeros", "iosxr"}
                or row["problem"] == "link_down"
                else []
            )
        return build_benchmark_isp_experiment(
            dict(
                scenario=scenario,
                deployment=options,
                supported=True,
                benchmark_cases=cases,
                features=[k for k in ("rpki", "rtbh") if getattr(env, k, False)],
            )
        )
    model = getattr(env, "model", None)
    if type(model) in {OpenFlowClos, P4Clos, GatewayFabricModel}:
        return build_forwarding_experiment(scenario, topo_size=env.topo_size)
    if isinstance(model, ClosFabricModel) and getattr(env, "routing_design", None):
        return build_routing_clos_experiment(
            env.topo_size, device_profile=getattr(env, "device_profile", None) or "frr"
        )
    models = getattr(env, "ROUTING_MODELS", set()) & {
        "srl-bgp",
        "iosxr-bgp",
        "routeros-bgp",
    }
    if models and hasattr(env, "BGP_ROUTERS"):
        return build_direct_bgp_experiment(scenario, routing_model=min(models))
    return None


def modeled_impact(report, intent_ids, expected_failed_ids):
    """Assess every modeled predicate and preserve the verifier's scope reasons."""
    exclusions = {
        result.intent: result.reason
        for result in report.results
        if result.status == "unsupported" and result.evidence.get("model_limitation")
    }
    assessed = report.model_copy(
        update={
            "results": tuple(r for r in report.results if r.intent not in exclusions)
        }
    )
    impact = assess_fault_impact(
        [assessed],
        intent_ids=set(intent_ids) - exclusions.keys(),
        expected_failed_ids=expected_failed_ids,
    )
    return impact, exclusions


def deployment_key(row):
    return evidence_digest([row["scenario"], deployment_options(row)])


def json_digests(directory):
    return {
        str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.rglob("*.json"))
    }


def committed_checks(env, row, directory):
    from nika.validation.batfish.kathara import build_kathara_snapshot
    from nika.validation.batfish.overlay import build_overlay_snapshot
    from nika.validation.batfish.service import ensure_batfish_service
    from nika.validation.batfish.verifier import BatfishVerifier
    from nika.workflows.validation.static import run_static_validation

    contract = env.get_validation_contract()
    if contract and getattr(env, "igp", None) == "isis" and env.device_profile == "frr":
        from nika.validation.batfish.snapshot import build_isp_render_snapshot
        from nika.workflows.validation.netlab import render_design_for_analysis

        spec = design_spec(env, row)
        configs, device = render_design_for_analysis(
            spec, env, None, directory / "analysis-netlab"
        )
        snapshot = build_isp_render_snapshot(
            env, contract, directory, configs=configs, device=device
        )
        ensure_batfish_service()
        report = BatfishVerifier().verify(contract, snapshot)
        report.write(directory / "committed.json")
        reports = {"batfish": report}
    else:
        reports = (
            run_static_validation(
                net_env=env, contract=contract, artifact_dir=directory
            )
            if contract
            else {}
        )
    if (
        not reports
        and stores_configs(row["scenario"])
        and getattr(env, "routing_design", None)
    ):
        contract = contract or ValidationContract(
            contract_id="config-sanity",
            scenario=row["scenario"],
            design_source={},
            intents=(),
        )
        from nika.net_env.native_routers import design_analyzed_routers

        analyzed = design_analyzed_routers(env)
        if analyzed and env.bgp_import_peers():
            builder = partial(build_kathara_snapshot, routing_model="linux-static")
        elif analyzed:
            from nika.net_env.synthesis.netlab_kathara import generate_kathara_configs

            configs = generate_kathara_configs(
                env, None, directory / "analysis-netlab", as_frr=True
            )
            builder = partial(build_kathara_snapshot, configs=configs)
        else:
            builder = (
                build_overlay_snapshot
                if env.bgp_import_peers()
                else build_kathara_snapshot
            )
        snapshot = builder(env, contract, directory / "committed")
        ensure_batfish_service()
        report = BatfishVerifier().verify(contract, snapshot)
        report.write(directory / "committed.json")
        reports = {"batfish": report}
    reasons = {}
    for report in reports.values():
        impact, exclusions = modeled_impact(
            report, [i.id for i in contract.intents], []
        )
        if not report.sanity or impact["status"] != "passed":
            raise ValueError(
                f"Committed configuration failed validation: {impact['violations']}"
            )
        scope = set(exclusions.values())
        snapshot = report.metadata.get("snapshot", {})
        if snapshot.get("unmodeled_protocols"):
            scope.add(snapshot["scope"])
        if scope:
            reasons["static_scope"] = "; ".join(sorted(scope))[:320]
    return reasons, bool(reports), bool(contract and contract.intents)


def _verify_case_contract(env, row):
    """Validate member injections and declared ground-truth root causes offline."""
    problem_label = str(row.get("problem") or "")
    has_declared_gt = "root_causes" in row and row["root_causes"] is not None
    if is_healthy_case(problem_label):
        if row.get("root_causes"):
            raise ValueError("Healthy case must not declare root_causes")
        return
    problems = row_problems(row)
    inject_map = nested_inject_map(row)
    topo_size = str(row.get("topo_size") or "")
    release = row.get("_release")
    options = deployment_options(row)
    isp_options = {
        key: value
        for key, value in options.items()
        if key not in {"topo_size", "release"}
    }
    if len(problems) > 1:
        _load_inventory(env)
        for member in problems:
            validate_benchmark_case(
                row["scenario"],
                member,
                inject_map[member],
                topo_size,
                isp_options=isp_options or None,
                net_env=env,
                release=release,
            )
        if release is None:
            truth = ground_truth_for_multi_case(
                problems=problems,
                params=inject_map,
                scenario=row["scenario"],
                topo_size=topo_size,
                net_env=env,
                topo=row.get("topo"),
                igp=row.get("igp"),
                bgp_mode=row.get("bgp_mode"),
                rpki=row.get("rpki"),
            )
        else:
            causes = []
            for member in problems:
                piece = ground_truth_for_case(
                    problem=member,
                    params=inject_map[member],
                    scenario=row["scenario"],
                    topo_size=topo_size,
                    net_env=env,
                    release=release,
                )
                causes.extend(piece.root_causes)
            truth = ProblemGroundTruth(
                is_anomaly=True,
                root_causes=causes,
                failure_domain="multiple_faults",
            )
        if has_declared_gt:
            assert_root_causes_match(truth, row["root_causes"])
        return
    if has_declared_gt:
        truth = ground_truth_for_case(
            problem=problems[0],
            params=inject_map[problems[0]],
            scenario=row["scenario"],
            topo_size=topo_size,
            net_env=env,
            release=release,
        )
        assert_root_causes_match(truth, row["root_causes"])


def verify_case(row, directory, baseline, designs, batfish):
    env = load_offline_net_env(row["scenario"], **deployment_options(row))
    _verify_case_contract(env, row)
    spec = design_spec(env, row)
    key = deployment_key(row)
    if key not in baseline:
        root = directory.parent / "deployments" / key
        root.mkdir(parents=True, exist_ok=True)
        try:
            baseline[key] = committed_checks(env, row, root)
        except Exception as exc:
            baseline[key] = ValueError(str(exc))
        baseline[key] = baseline[key], evidence_digest(json_digests(root))
    result, digest = baseline[key]
    write_json_atomic(
        directory / "deployment.json", {"deployment": key, "sha256": digest}
    )
    if isinstance(result, Exception):
        raise ValueError(str(result))
    reasons, reports, intents = result
    reasons = dict(reasons)
    modeled = False
    if spec:
        identity = evidence_digest([key, spec.model_dump(mode="json")])
        root = directory.parent / "designs" / identity
        if identity not in designs:
            try:
                designs[identity] = validate_scenario_design(
                    spec,
                    root,
                    batfish_verifier=None
                    if spec.routing_model == "netkat"
                    else batfish(),
                )
            except Exception as exc:
                designs[identity] = ValueError(str(exc))
            designs[identity] = designs[identity], evidence_digest(json_digests(root))
        summary, digest = designs[identity]
        write_json_atomic(
            directory / "design.json", {"design": identity, "sha256": digest}
        )
        if isinstance(summary, Exception):
            raise ValueError(str(summary))
        if summary.get("status") != "passed" or "healthy" not in summary.get(
            "static", {}
        ):
            raise ValueError("Static design verification failed")
        problems = row_problems(row)
        if is_healthy_case(str(row.get("problem") or "")):
            checks = [(row["problem"], row.get("inject") or {})]
        elif len(problems) > 1:
            inject_map = nested_inject_map(row)
            checks = [(member, inject_map[member]) for member in problems]
        else:
            checks = [(row["problem"], row.get("inject") or {})]
        member_modeled = []
        for member, params in checks:
            declared_models = [
                f
                for f in spec.failure_checks
                if f.problem == member
                and f.params == params
                and (f.changes or f.static_edits)
            ]
            if any(
                f.name not in summary.get("failure_models", {}) for f in declared_models
            ):
                raise ValueError("Missing declared fault impact result")
            one_modeled = any(
                f.problem == member
                and f.params == params
                and summary.get("failure_models", {})
                .get(f.name, {})
                .get("impact", {})
                .get("must_fail_ids")
                for f in spec.failure_checks
            )
            one_modeled |= member == "link_down" and any(
                i.host_name == params.get("host_name")
                and i.intf_name == params.get("intf_name")
                for i in spec.incidents
            )
            member_modeled.append(one_modeled)
        modeled = bool(member_modeled) and all(member_modeled)
    if reports and not spec and not intents:
        reasons["static_healthy"] = (
            "Configuration parse and sanity checked; deployment declares no healthy intents"
        )
    if not reports and not spec:
        reasons["static_healthy"] = (
            "Deployment has no static snapshot adapter or authored design specification"
        )
    if not modeled:
        reasons["static_fault"] = "No static fault specification for this injection"
    return reasons


def _check_stored_configs(scenario):
    stderr = StringIO()
    try:
        with redirect_stderr(stderr):
            env_render(scenario=[scenario], check=True)
    except typer.Exit as exc:
        reason = stderr.getvalue().strip() or str(exc)
        raise ValueError(
            reason or f"Configuration check exited with {exc.exit_code}"
        ) from exc
    finally:
        if output := stderr.getvalue():
            typer.echo(output, err=True, nl=False)


def _run_static_shard(shard, directory):
    run_static(shard, directory, jobs=1)
    return directory / "static.json"


def run_static(rows, directory, *, jobs=1):
    if jobs > 1:
        shards = [shard for shard in shard_rows(rows, jobs) if shard]
        if len(shards) > 1:
            directory.mkdir(parents=True, exist_ok=True)
            context = multiprocessing.get_context("spawn")
            with ProcessPoolExecutor(
                max_workers=len(shards), mp_context=context
            ) as pool:
                paths = list(
                    pool.map(
                        _run_static_shard,
                        shards,
                        [directory / f"shard-{i}" for i in range(len(shards))],
                    )
                )
            return merge_records(paths, rows, directory)

    @cache
    def batfish():
        from nika.validation.batfish.service import ensure_batfish_service
        from nika.validation.batfish.verifier import BatfishVerifier

        ensure_batfish_service()
        return BatfishVerifier()

    commit, dirty = read_git_commit()
    directory.mkdir(parents=True, exist_ok=True)
    configs = {}
    config_errors = {}
    baseline, designs = {}, {}
    cases = {}
    for row in rows:
        key = case_id(row)
        scenario = row["scenario"]
        evidence = directory / key
        evidence.mkdir(exist_ok=True)
        reasons = {}
        stages = dict.fromkeys(("config", "static_healthy", "static_fault"), "pass")
        try:
            if scenario in config_errors:
                raise config_errors[scenario]
            if scenario not in configs:
                if stores_configs(scenario):
                    _check_stored_configs(scenario)
                configs[scenario] = stores_configs(scenario)
            if not configs[scenario]:
                reasons["config"] = "Deployment has no stored router configurations"
                stages["config"] = "not_applicable"
            reasons.update(verify_case(row, evidence, baseline, designs, batfish))
            for stage in stages.keys() & reasons.keys():
                stages[stage] = "not_applicable"
        except Exception as exc:
            stage = "config" if scenario not in configs else "static_healthy"
            if stage == "config":
                config_errors[scenario] = exc
                stages["static_healthy"] = "not_run"
            stages[stage] = "fail"
            stages["static_fault"] = "no_evidence"
            reasons[stage] = str(exc)[:320] or type(exc).__name__
        files = json_digests(evidence)
        typer.echo(
            f"{scenario} {key[:12]} {stages}"
            + (f" {reasons}" if "fail" in stages.values() else ""),
        )
        cases[key] = dict(
            stages=stages,
            reasons=reasons,
            evidence_sha256=evidence_digest([row, stages, reasons, files]),
        )
    record = dict(
        git_commit=commit,
        git_dirty=dirty or read_git_commit() != (commit, dirty),
        cases=cases,
    )
    write_json_atomic(directory / "static.json", record)
    return record


def shard_rows(rows, count):
    groups = defaultdict(list)
    for row in rows:
        groups[deployment_key(row)].append(row)
    shards = [[] for _ in range(count)]
    for key in sorted(groups, key=lambda key: (-len(groups[key]), key)):
        min(shards, key=len).extend(groups[key])
    return shards


def merge_records(paths, rows, directory):
    cases = {}
    commit, dirty = read_git_commit()
    for path in paths:
        record = json.loads(path.read_text())
        if record["git_commit"] != commit:
            raise ValueError(f"Static shard commit differs: {path}")
        if cases.keys() & record["cases"].keys():
            raise ValueError(f"Overlapping static shard: {path}")
        cases.update(record["cases"])
        dirty |= record["git_dirty"]
    if set(cases) != {case_id(row) for row in rows}:
        raise ValueError("Static shards do not cover the selected cases")
    result = dict(git_commit=commit, git_dirty=dirty, cases=dict(sorted(cases.items())))
    write_json_atomic(directory / "static.json", result)
    return result


if __name__ == "__main__":
    from scripts.release_admission.matrix import admission_plan, input_arguments

    parser = argparse.ArgumentParser(description=__doc__)
    input_arguments(parser)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--shard-index", type=int, default=0)
    parser.add_argument("--shard-count", type=int, default=1)
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--merge", type=Path, nargs="+", metavar="STATIC_JSON")
    args = parser.parse_args()
    if not 0 <= args.shard_index < args.shard_count:
        parser.error("require 0 <= shard-index < shard-count")
    if args.jobs < 1:
        parser.error("require --jobs >= 1")
    rows = admission_plan(args.release, args.cases_file)
    result = (
        merge_records(args.merge, rows, args.output)
        if args.merge
        else run_static(
            shard_rows(rows, args.shard_count)[args.shard_index],
            args.output,
            jobs=args.jobs,
        )
    )
    raise SystemExit(
        int(any("fail" in item["stages"].values() for item in result["cases"].values()))
    )
