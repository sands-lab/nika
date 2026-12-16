"""Construct scenario candidates and verify their original behavioral specifications."""

from __future__ import annotations

import json
import shlex
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from nika.execution.fault_inject import (
    inject_failure,
    inject_prepared_failure,
    prepare_failure,
)
from nika.failures.link_interface.link import LinkFailure, LinkFailureParams
from nika.failures.support.polling import wait_until
from nika.net_env.isp.kathara.intents import verify_isp_contract
from nika.net_env.native_routers import (
    native_platform,
    native_validation,
    require_native_validation,
    verify_native_router_contract,
)
from nika.net_env.net_env_pool import get_net_env_instance
from nika.net_env.synthesis.completion import complete_routing
from nika.net_env.synthesis.parameters import RoutingParameters
from nika.net_env.synthesis.requirements import resolve_routing_requirements
from nika.utils.logger import system_logger
from nika.validation.batfish.kathara import build_kathara_snapshot
from nika.validation.batfish.service import batfish_service
from nika.validation.batfish.verifier import BatfishVerifier
from nika.workflows.validation import netlab
from nika.workflows.validation.impact import assess_fault_impact, matches_counterexample
from nika.workflows.validation.scenario_build import (
    configuration_manifest,
    save_candidate_configs,
    validation_session,
)
from nika.workflows.validation.scenario_spec import (
    ENV_ROUTING_MODELS,
    RoutingFailureCheck,
    ScenarioExperiment,
    ScenarioIncident,
)

if TYPE_CHECKING:
    from nika.net_env.base import NetworkEnvBase
    from nika.net_env.contract import ValidationReport
    from nika.net_env.synthesis.configuration import RouterConfigs
    from nika.runtime.base import LabRuntime
    from nika.utils.session import Session
    from nika.workflows.validation.method_comparison import MethodComparison

_SRL = {"srl-bgp", "srl-isp"}
_XR = {"iosxr-bgp", "iosxr-isp"}
_VENDOR = _XR | {"routeros-bgp", "routeros-isp"}
# XR commits and configuration replacement can take a minute on a loaded host.
NATIVE_CONFIG_TIMEOUT_SEC = 300


def _write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n")


def _runtime_verifier(
    spec: ScenarioExperiment, env, *, runtime: bool, use_netlab: bool
):
    """Check supported capabilities before invoking any solver or analyzer."""
    model = spec.routing_model
    if getattr(env, "native_routers", None):
        # Only the Ethernet FRR/Linux projections export native routers.
        if model not in {"frr", "linux-static"}:
            raise ValueError(
                "Scenario experiments cover mixed-vendor deployments only with "
                "the frr or linux-static routing model"
            )
        require_native_validation(env)
    if model == "sonic":
        if "sonic" not in env.ROUTING_MODELS:
            raise ValueError(
                "The sonic routing model requires a SONiC deployment "
                "(deployment.device_profile: sonic)"
            )
        # SONiC routers have no native fault restoration or contract observation
        # bound in this workflow yet; their runtime checks run in `nika env run`.
        if runtime:
            raise ValueError(
                "SONiC scenario experiments cover static analysis only; native "
                "execution is not bound for SONiC routers"
            )
    if use_netlab:
        netlab.check_netlab_scope(env)

    if model in _SRL:
        from nika.net_env.srl_validation import verify_srl_contract

        if model != "srl-isp" and (
            "srl-bgp" not in env.ROUTING_MODELS or spec.completion is None
        ):
            raise ValueError(
                "SR Linux routing experiments require a supported completion sketch"
            )
        if spec.failure_checks and model != "srl-isp":
            raise ValueError(
                "FRR configuration-failure restoration cannot be used on SR Linux"
            )

        return verify_srl_contract
    if model in _VENDOR:
        from nika.net_env.vendor_validation import (
            verify_iosxr_contract,
            verify_routeros_contract,
        )

        if (
            model not in env.ROUTING_MODELS
            or not hasattr(env, "BGP_CONFIG_PATH")
            or spec.completion is None
        ):
            raise ValueError(
                "Native BGP experiments require a supported completion sketch"
            )
        if spec.failure_checks:
            raise ValueError(
                "Native vendor experiments require vendor-specific configuration restoration"
            )

        return verify_iosxr_contract if model in _XR else verify_routeros_contract
    return None if model == "sonic" else verify_isp_contract


def _check_requirements(
    spec: ScenarioExperiment, output: Path
) -> tuple[set[str], set[str]]:
    """Validate names and coverage against the original static and runtime scopes."""
    states = (
        *spec.incidents,
        *spec.counterexamples,
        *spec.runtime_counterexamples,
        *spec.failure_checks,
    )
    if len({"healthy", *(state.name for state in states)}) != len(states) + 1:
        raise ValueError("Operating states and counterexamples require distinct names")

    contracts = (spec.healthy, *(state.requirements for state in spec.incidents))
    if any(intent.property == "waypoint" for c in contracts for intent in c.intents):
        raise ValueError(
            "This Ethernet routing workflow does not yet resolve runtime waypoint identities"
        )
    if any(c.scenario != spec.scenario for c in contracts):
        raise ValueError("Requirements must name the deployed scenario")
    extra_contracts = [
        spec.runtime_requirements,
        *(i.runtime_requirements for i in spec.incidents),
        *(f.requirements for f in spec.failure_checks),
    ]
    for contract in (*contracts, *extra_contracts):
        if contract is not None and (
            contract.scenario != spec.scenario or not contract.intents
        ):
            raise ValueError(
                "Every declared requirement set must be nonempty and name the deployed scenario"
            )
    static_ids = {i.id for i in spec.healthy.intents}
    additional_ids = (
        {i.id for i in spec.runtime_requirements.intents}
        if spec.runtime_requirements
        else set()
    )
    runtime_ids = static_ids | additional_ids
    if static_ids & additional_ids:
        raise ValueError(
            "Additional runtime requirements must use distinct original IDs"
        )
    for check in spec.counterexamples:
        if not static_ids.issuperset(check.expected_failed_ids):
            raise ValueError(
                "Static counterexamples must reference original static requirement IDs"
            )
    for check in (*spec.failure_checks, *spec.runtime_counterexamples):
        if not runtime_ids.issuperset(check.expected_failed_ids):
            raise ValueError("Failure checks must reference original requirement IDs")
    for failure in spec.failure_checks:
        if not runtime_ids.issuperset(failure.unconstrained_ids):
            raise ValueError(
                "Unconstrained fault intents must reference original requirement IDs"
            )
        if not set(failure.expected_failed_ids).isdisjoint(failure.unconstrained_ids):
            raise ValueError(
                "Mandatory and unconstrained fault intents must be disjoint"
            )

    _write_json(
        output / "verification-coverage.json",
        {
            "static": sorted(static_ids),
            "runtime": sorted(runtime_ids),
            "runtime_only": sorted(additional_ids),
        },
    )
    return static_ids, runtime_ids


def _snapshot_builder(model: str, env, syntax: str | None):
    """Bind the snapshot exporter to the syntax Batfish actually reads."""
    if model in {"srl-isp", "routeros-isp", "frr-isis"}:
        from nika.validation.batfish.snapshot import build_isp_render_snapshot

        return partial(build_isp_render_snapshot, env, device=syntax)
    if model in {"srl-bgp", "routeros-bgp"}:
        from nika.validation.batfish.snapshot import build_lab_render_snapshot

        return partial(build_lab_render_snapshot, env)
    if model in _XR:
        from nika.validation.batfish.vendor_bgp import build_vendor_snapshot

        return partial(build_vendor_snapshot, env, routing_model=model)
    if model == "sonic":
        from nika.validation.batfish.sonic import build_sonic_snapshot

        return partial(build_sonic_snapshot, env, routing_model=model)
    return partial(build_kathara_snapshot, env, routing_model=model)


def _deployment_configs(
    env, model: str, native_routers: dict[str, str]
) -> dict[str, str]:
    if model in _SRL:
        import yaml

        return {
            node: yaml.safe_dump(doc, sort_keys=False)
            for node, doc in env.routing_documents.items()
        }
    if model in _VENDOR:
        from nika.validation.batfish.vendor_bgp import vendor_configs

        return vendor_configs(env)
    if model == "sonic":
        return {name: r.frr_conf for name, r in env.sonic_routers.items()}
    frr = "etc/frr/frr.conf"
    configs = {
        name: machine.fs.readtext(frr)
        for name, machine in env.lab.machines.items()
        if machine.fs and machine.fs.exists(frr)
    }
    configs.update((n, env.deployment_configs[n]) for n in native_routers)
    return configs


@dataclass(frozen=True)
class _Candidate:
    """One completed design with distinct analysis and deployment inputs."""

    spec: ScenarioExperiment
    output: Path
    env: NetworkEnvBase
    parameters: RoutingParameters | None
    native_routers: dict[str, str]
    configs: RouterConfigs
    analysis: dict[str, str]
    rendered: set[str]
    generated: set[str] | None
    snapshot: Callable
    verify: Callable | None
    static_ids: set[str]
    runtime_ids: set[str]

    def changed_configs(self, name, changes, edits):
        """Re-render design changes only on netlab routers. Apply other edits verbatim."""
        from_netlab = self.rendered.union(self.generated or ())
        configs = self.analysis.copy()
        for change in changes:
            if change.node not in from_netlab and change.node not in edits:
                raise ValueError(f"{name} needs a text edit for {change.node}")
        changed = {c.node for c in changes}
        directory = self.output / "changes" / name
        if changed & self.rendered:
            rendered, _ = netlab.render_design_for_analysis(
                self.spec, self.env, self.parameters, directory / "analysis", changes
            )
            configs.update({n: rendered[n] for n in self.rendered})
        if self.generated and changed & self.generated:
            rendered = netlab.generate_configs(
                self.env, self.parameters, directory / "netlab", changes
            )
            configs.update({n: rendered[n] for n in self.generated})
        for node, (old, new) in edits.items():
            if node in changed and node in from_netlab:
                continue
            if configs[node].count(old) != 1:
                raise ValueError(
                    f"{name} must identify exactly one configuration statement"
                )
            configs[node] = configs[node].replace(old, new, 1)
        return configs

    def shutdown_ports(self, incident: ScenarioIncident):
        env = self.env
        if self.spec.routing_model in _SRL or self.spec.routing_model == "sonic":
            endpoint = f"{incident.host_name}:{incident.intf_name}"
            lab_spec = env.get_lab_spec()
            if lab_spec is None:
                raise ValueError("Missing Containerlab topology for link shutdown")
            (link,) = [link for link in lab_spec.links if endpoint in link.endpoints]
            return [tuple(e.split(":")) for e in link.endpoints]
        lab = env.require_lab()
        machine = lab.machines[incident.host_name]
        link = machine.interfaces[int(incident.intf_name.removeprefix("eth"))].link
        return [
            (n, f"eth{index}")
            for n in link.machines
            for index, interface in lab.machines[n].interfaces.items()
            if interface.link.name == link.name
        ]


def _construct(
    spec: ScenarioExperiment,
    output: Path,
    *,
    runtime: bool,
    image: str,
    parameters: RoutingParameters | None,
    use_netlab: bool,
):
    """Resolve requirements before synthesis and seal the exact deployed candidate."""
    deploy_options = spec.deployment.model_dump(exclude_none=True)
    build_env = partial(get_net_env_instance, spec.scenario, topo_size=spec.topo_size)
    if spec.routing_model in ENV_ROUTING_MODELS:
        deploy_options["routing_model"] = spec.routing_model
    env = build_env(**deploy_options)
    native_routers = dict(getattr(env, "native_routers", {}))

    verify = _runtime_verifier(spec, env, runtime=runtime, use_netlab=use_netlab)
    spec = resolve_routing_requirements(spec, env)
    (output / "resolved-spec.json").write_text(spec.model_dump_json(indent=2) + "\n")

    static_ids, runtime_ids = _check_requirements(spec, output)
    if spec.completion is None:
        if parameters is not None:
            raise ValueError("A completed stage requires a declared completion sketch")
    else:
        if parameters is None:
            sketch = env
            if native_routers:
                # Native routers translate the same FRR sketch.
                options = deploy_options.copy()
                options.pop("device_profile", None)
                sketch = build_env(**options)
            parameters = complete_routing(
                spec, sketch, output / "netcomplete", image=image
            )
        else:
            parameters = RoutingParameters.model_validate(parameters)
        (output / "routing-parameters.json").write_text(
            parameters.model_dump_json(indent=2) + "\n"
        )
        env = build_env(
            routing_parameters=parameters.model_dump(mode="json"),
            **deploy_options,
        )

    if native_routers:
        verify = verify_native_router_contract(env, verify)
    analysis_render, syntax = netlab.render_design_for_analysis(
        spec, env, parameters, output / "analysis-netlab"
    )
    generated = None
    model = spec.routing_model
    if use_netlab:
        from nika.net_env.synthesis.configuration import apply_routing_configs

        generated = netlab.generate_configs(env, parameters, output / "netlab")
        apply_routing_configs(env, generated)
    router_configs = _deployment_configs(env, model, native_routers)
    if generated is not None:
        if model in _SRL:
            controls, profile = router_configs, "nokia_srlinux"
        else:
            controls = generated
            default = model.split("-")[0] if model in _VENDOR else "frr"
            profile = getattr(env, "device_profile", default)
        spec = netlab.bind_runtime_controls(spec, controls, profile)
        (output / "resolved-spec.json").write_text(
            spec.model_dump_json(indent=2) + "\n"
        )
    if analysis_render:
        analysis_dir = output / "analysis-configs"
        analysis_dir.mkdir(exist_ok=True)
        for name, config in analysis_render.items():
            (analysis_dir / f"{name}.conf").write_text(config)

    candidates = save_candidate_configs(
        output / "candidate-configs", env, router_configs, yaml=model in _SRL
    )

    candidate = _Candidate(
        spec=spec,
        output=output,
        env=env,
        parameters=parameters,
        native_routers=native_routers,
        configs=candidates,
        analysis={**candidates, **analysis_render},
        rendered=set(analysis_render),
        generated=None
        if generated is None
        else generated.keys() - analysis_render.keys(),
        snapshot=_snapshot_builder(model, env, syntax),
        verify=verify,
        static_ids=static_ids,
        runtime_ids=runtime_ids,
    )
    return candidate, syntax


def _construction_summary(
    candidate: _Candidate, syntax: str | None, synthesized_here: bool
) -> dict[str, object]:
    spec, parameters = candidate.spec, candidate.parameters
    summary: dict[str, dict] = {
        "static": {},
        "runtime": {},
        "counterexamples": {},
        "configuration": configuration_manifest(
            candidate.output, spec, candidate.configs
        ),
    }
    if candidate.rendered:
        summary["static_analysis"] = {
            "design_rendering": syntax,
            "rendered_routers": sorted(candidate.rendered),
            "scope": "the routing design; native configuration syntax is "
            "checked only by native execution",
        }
    if candidate.generated is not None:
        from nika.net_env.synthesis.netlab import NETLAB_VERSION

        summary["configuration"].update(generator="netlab", version=NETLAB_VERSION)
        retained = netlab.retained_capabilities(spec, candidate.env)
        if retained:
            summary["configuration"]["retained"] = retained
    if parameters is not None:
        if spec.completion is None:
            raise ValueError("Routing parameters require a completion specification")
        summary["synthesis"] = {
            "backend": "netcomplete" if synthesized_here else "provided-stage-output",
            "kind": "composite"
            if isinstance(spec.completion, tuple)
            else spec.completion.kind,
            "parameters": {name: len(values) for name, values in parameters if values},
        }

    return dict(summary)


def _passed(report: ValidationReport) -> bool:
    return report.status == "passed" and all(
        r.status == "passed" for r in report.results
    )


def _accept(report: ValidationReport, path: Path):
    report.write(path)
    if not _passed(report):
        raise RuntimeError(f"Requirements did not pass: {path}")
    return {"passed": len(report.results), "failed": 0}


def _impact(path: Path, reports, scope, check):
    impact = assess_fault_impact(
        reports,
        intent_ids=scope,
        expected_failed_ids=check.expected_failed_ids,
        unconstrained_ids=getattr(check, "unconstrained_ids", ()),
    )
    _write_json(path, impact)
    return impact


def _validate_static(candidate: _Candidate, verifier: BatfishVerifier, summary: dict):
    spec, output = candidate.spec, candidate.output
    # Linux-static reads kernel routes instead of FRR overrides.
    overrides = (
        {} if spec.routing_model == "linux-static" else {"configs": candidate.analysis}
    )
    for state in (None, *spec.incidents):
        name = state.name if state else "healthy"
        contract = state.requirements if state else spec.healthy
        shutdown = candidate.shutdown_ports(state) if state else []
        snapshot = candidate.snapshot(
            contract, output / name, shutdown=shutdown, **overrides
        )
        summary["static"][name] = _accept(
            verifier.verify(contract, snapshot), output / f"static-{name}.json"
        )
        system_logger.info(
            "static %s %s %s", spec.scenario, name, summary["static"][name]
        )

    def analyze(control, edits, name, report_name):
        configs = candidate.changed_configs(control.name, control.changes, edits)
        snapshot = candidate.snapshot(spec.healthy, output / name, configs=configs)
        report = verifier.verify(spec.healthy, snapshot)
        report.write(output / f"{report_name}.json")
        return snapshot, report

    for mutation in spec.counterexamples:
        edits = (
            {}
            if mutation.old is None
            else {mutation.node: (mutation.old, mutation.new)}
        )
        _, report = analyze(
            mutation, edits, mutation.name, f"counterexample-{mutation.name}"
        )
        if not matches_counterexample(report, mutation.expected_failed_ids) or any(
            result.status != "passed" for result in report.sanity
        ):
            raise RuntimeError(
                f"Counterexample did not yield exactly its predeclared violations: {mutation.name}"
            )
        summary["counterexamples"][mutation.name] = {
            "status": "rejected",
            "failed_ids": sorted(set(mutation.expected_failed_ids)),
        }
    for failure in spec.failure_checks:
        if not failure.static_edits and not failure.changes:
            continue

        model = f"model-{failure.name}"
        snapshot, report = analyze(failure, failure.static_edits, model, model)
        impact = _impact(
            output / f"impact-{model}.json", [report], candidate.static_ids, failure
        )
        if impact["status"] != "passed":
            raise RuntimeError(
                f"Modeled fault violated its authored impact requirements: {failure.name}"
            )
        if failure.requirements:
            positive = verifier.verify(failure.requirements, snapshot)
            _accept(positive, output / f"{model}-state.json")
        summary.setdefault("failure_models", {})[failure.name] = {
            "mandatory_failed_ids": list(failure.expected_failed_ids),
            "predicted_failed_ids": impact["failed_ids"],
            "impact": impact,
        }


@contextmanager
def _registered_fault(
    candidate: _Candidate,
    backend: LabRuntime,
    session: Session,
    failure: RoutingFailureCheck,
):
    """Use the original injection snapshot for SR Linux and saved configs elsewhere."""
    native_routers = candidate.native_routers
    native_srl = candidate.spec.routing_model in _SRL
    nodes = () if native_srl else failure.restore_nodes
    originals = {n: candidate.configs[n] for n in nodes if n not in native_routers}
    from nika.failures.support.router_ops import RouterFaultOps

    native = {}
    for node in nodes:
        if node not in native_routers:
            continue
        provider = native_platform(native_routers[node]).fault_ops
        ops = provider(backend, node) if provider is not None else None
        if not isinstance(ops, RouterFaultOps):
            raise ValueError(f"No router configuration provider for {node}")
        native[node] = ops
    running = [(ops, ops.save_config()) for ops in native.values()]
    nft_rules = {
        node: backend.list_nft_ruleset(node) for node in failure.restore_nft_nodes
    }
    names = [failure.failure]
    prepared = prepare_failure(session, names, failure.params) if native_srl else None
    try:
        if prepared is not None:
            inject_prepared_failure(
                session, names, prepared, param_overrides=failure.params
            )
        else:
            inject_failure(
                names, session_id=session.session_id, param_overrides=failure.params
            )
        yield
    finally:
        if prepared is not None:
            prepared.recover()
        for node, rules in nft_rules.items():
            backend.exec(
                node,
                "nft flush ruleset && printf %s " + shlex.quote(rules) + " | nft -f -",
            )
        for node, commands in failure.recovery_commands.items():
            for command in commands:
                backend.exec(node, command)
        for node, config in originals.items():
            backend.exec(
                node,
                f"printf %s {shlex.quote(config)} > /etc/frr/frr.conf && service frr restart",
            )
        for ops, saved in running:
            ops.restore_config(saved)


@dataclass
class _RuntimeChecks:
    candidate: _Candidate
    backend: LabRuntime
    verify: Callable
    comparison: MethodComparison | None
    summary: dict

    def _observe(self, stage, contract, report):
        if not self.comparison:
            return
        output = self.candidate.output
        incident = stage.removesuffix("-additional")
        path = None
        if stage == "healthy" or stage.endswith(("-restored", "-recovered")):
            path = output / "static-healthy.json"
        elif stage.startswith("failure-"):
            path = output / ("model-" + stage.removeprefix("failure-") + ".json")
        elif any(incident == i.name for i in self.candidate.spec.incidents):
            path = output / f"static-{incident}.json"
        self.comparison.observe(stage, contract, [report], path)

    def check(self, name, contract):
        spec = self.candidate.spec
        path = self.candidate.output / f"runtime-{name}.json"
        deadline = time.monotonic() + spec.convergence_timeout_sec
        while True:
            report = self.verify(contract=contract)
            report.write(path)
            if _passed(report):
                break
            if time.monotonic() > deadline:
                raise RuntimeError(f"Requirements did not pass: {path}")
            time.sleep(3)
        counts = {"passed": len(report.results), "failed": 0}
        self.summary["runtime"][name] = counts
        self._observe(name, contract, report)
        system_logger.info("runtime %s %s %s", spec.scenario, name, counts)

    def check_state(self, stage, incident: ScenarioIncident | None = None):
        spec = self.candidate.spec
        self.check(stage, incident.requirements if incident else spec.healthy)
        extra = incident.runtime_requirements if incident else spec.runtime_requirements
        if extra:
            self.check(stage + "-additional", extra)

    def reject(self, name, control):
        spec, output = self.candidate.spec, self.candidate.output
        contracts = [spec.healthy]
        if spec.runtime_requirements:
            contracts.append(spec.runtime_requirements)
        deadline = time.monotonic() + spec.convergence_timeout_sec
        while True:
            reports = [self.verify(contract=c) for c in contracts]
            for index, report in enumerate(reports):
                report.write(output / f"{name}-{index}.json")
            impact = _impact(
                output / f"impact-{name}.json",
                reports,
                self.candidate.runtime_ids,
                control,
            )
            if impact["status"] == "passed":
                self._observe(name, spec.healthy, reports[0])
                return impact["failed_ids"]
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"Fault did not produce its predeclared original violations: {name}"
                )
            time.sleep(3)

    def check_faults(self, session: Session):
        for failure in self.candidate.spec.failure_checks:
            with _registered_fault(self.candidate, self.backend, session, failure):
                stage = "failure-" + failure.name
                if failure.requirements:
                    self.check(stage + "-state", failure.requirements)
                failed = self.reject(stage, failure)
                result = {"failure": failure.failure, "failed_ids": sorted(failed)}
                model = self.summary.get("failure_models", {}).get(failure.name)
                if model:
                    predicted = set(model["predicted_failed_ids"])
                    scope = self.candidate.static_ids
                    observed = set(failed) & scope
                    result["model_comparison"] = {
                        "scope_ids": sorted(scope),
                        "only_model_failed_ids": sorted(predicted - observed),
                        "only_runtime_failed_ids": sorted(observed - predicted),
                    }
                compatibility = self.summary.setdefault("failure_compatibility", {})
                compatibility[failure.name] = result
            self.check_state(failure.name + "-restored")

    def inspect_routes(self):
        env = self.candidate.env
        model = self.candidate.spec.routing_model
        if model in _VENDOR:
            from nika.net_env.isp.kathara.vendor import IspVendor
            from nika.net_env.simple_bgp import SimpleBGP

            if not isinstance(env, (SimpleBGP, IspVendor)):
                raise ValueError("Route inspection requires a native BGP deployment")
            node = next(iter(env.BGP_ROUTERS))
        else:
            node = next(iter(env.routers or ()), None)
        if node is not None and not isinstance(node, str):
            node = node.name
        if not node:
            return
        profile = self.candidate.native_routers.get(node)
        if not profile and model in _VENDOR:
            profile = model.split("-")[0]
        if profile:
            command = native_validation(profile).route_inspection_command
        elif model in _SRL:
            command = 'sr_cli "show network-instance default route-table ipv4-unicast summary"'
        else:
            command = "vtysh -c 'show ip route json'"
        observed = self.backend.exec(node, command)
        (self.candidate.output / "runtime-route-inspection.json").write_text(observed)

    def configure(self, mutation, commands):
        model = self.candidate.spec.routing_model
        node = mutation.node
        log = self.candidate.output / f"runtime-config-{mutation.name}.log"
        if model in _SRL:
            result = self.backend.srl_run_script(node, commands)
            with log.open("a") as stream:
                stream.write(result + "\n")
            if "Parsing error:" in result:
                raise RuntimeError(
                    f"SR Linux rejected the declared configuration operation: {result}"
                )
            return
        profile = self.candidate.native_routers.get(node)
        if profile or model in _XR:
            validation = native_validation(profile or "iosxr")
            command = validation.config_command(commands)
        elif model in _VENDOR:
            from nika.service.lab.routeros_api import CLI_COMMAND

            command = CLI_COMMAND.format(command="; ".join(commands))
        else:
            command = shlex.join(
                ["vtysh", *(x for line in commands for x in ("-c", line))]
            )
        with log.open("a") as stream:
            result = self.backend.exec(node, command, timeout=NATIVE_CONFIG_TIMEOUT_SEC)
            if result.startswith("[TIMEOUT]"):
                raise RuntimeError(f"Configuration operation timed out on {node}")
            stream.write(result + "\n")

    def check_counterexamples(self):
        for mutation in self.candidate.spec.runtime_counterexamples:
            try:
                self.configure(mutation, mutation.commands)
                failed = self.reject(
                    "runtime-counterexample-" + mutation.name, mutation
                )
                self.summary["counterexamples"][mutation.name] = {
                    "status": "rejected-in-runtime",
                    "failed_ids": sorted(failed),
                }
            finally:
                self.configure(mutation, mutation.recovery)
            self.check_state(mutation.name + "-recovered")

    def check_incidents(self, session_id, session):
        spec = self.candidate.spec
        for incident in spec.incidents:
            params = {
                "host_name": incident.host_name,
                "intf_name": incident.intf_name,
            }
            inject_failure(["link_down"], session_id=session_id, param_overrides=params)

            self.check_state(incident.name, incident)
            failure = LinkFailure(
                scenario_name=spec.scenario, **session.scenario_params
            )
            # Carrier observation can lag the recovery action on native routers.
            if not wait_until(
                lambda failure=failure, params=params: failure.recover_fault(
                    LinkFailureParams(**params)
                )["verified"],
                spec.convergence_timeout_sec,
            ):
                raise RuntimeError("Link recovery failed")

            # Carrier recovery preserves static routes. Record that the
            # validator replayed none and check routing as observed.
            _write_json(self.candidate.output / f"recovery-{incident.name}.json", [])
            self.check_state(incident.name + "-recovered")


def _validate_runtime(candidate: _Candidate, summary: dict, compare_methods: bool):
    spec = candidate.spec
    with validation_session(
        spec, candidate.output, candidate.parameters, configs=candidate.configs
    ) as (session_id, session, backend):
        comparison = None
        if compare_methods:
            from nika.workflows.validation.method_comparison import MethodComparison

            comparison = MethodComparison(candidate.env, backend, candidate.output)
        plan = None
        if spec.routing_model in {"srl-isp", "iosxr-isp", "routeros-isp"}:
            from nika.net_env.isp.environment import IspEnvironment

            if not isinstance(candidate.env, IspEnvironment):
                raise ValueError("ISP runtime checks require an ISP design")
            plan = candidate.env.plan
        if candidate.verify is None:
            raise ValueError(f"No runtime verifier for {spec.routing_model}")
        verify = partial(candidate.verify, backend, plan=plan)
        checks = _RuntimeChecks(candidate, backend, verify, comparison, summary)
        checks.check_state("healthy")
        checks.check_faults(session)
        checks.inspect_routes()
        checks.check_counterexamples()
        checks.check_incidents(session_id, session)
        return comparison


def validate_scenario_design(
    spec: ScenarioExperiment,
    output: Path,
    *,
    runtime: bool = False,
    image: str = "nika/netcomplete:experiment",
    parameters: RoutingParameters | None = None,
    batfish_verifier: BatfishVerifier | None = None,
    config_generator: str | None = None,
    compare_methods: bool = False,
) -> dict:
    """Validate a saved candidate statically, then optionally deploy and exercise it."""
    if spec.routing_model == "netkat":
        from nika.workflows.validation.forwarding import validate_forwarding_design

        if any(
            arg is not None for arg in (config_generator, parameters, batfish_verifier)
        ):
            raise ValueError(
                "Packet-forwarding experiments use their existing domain configuration generators"
            )
        return validate_forwarding_design(spec, output, runtime=runtime)
    if config_generator not in {None, "netlab"}:
        raise ValueError("Unknown configuration generator")
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    (output / "summary.json").unlink(missing_ok=True)
    # Save original behavior before resolving fixed address/session bindings.
    (output / "original-spec.json").write_text(spec.model_dump_json(indent=2) + "\n")

    candidate, syntax = _construct(
        spec,
        output,
        runtime=runtime,
        image=image,
        parameters=parameters,
        use_netlab=config_generator == "netlab",
    )
    summary = _construction_summary(candidate, syntax, parameters is None)
    if batfish_verifier is None:
        with batfish_service() as (_, port):
            _validate_static(candidate, BatfishVerifier(port=port), summary)
    else:
        _validate_static(candidate, batfish_verifier, summary)
    comparison = (
        _validate_runtime(candidate, summary, compare_methods) if runtime else None
    )
    if comparison:
        summary["method_comparison"] = comparison.summary
    summary["status"] = "passed"
    summary["validation_scope"] = "static-and-runtime" if runtime else "static-only"

    _write_json(output / "summary.json", summary)
    return summary
