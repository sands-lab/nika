"""Use the shared specification/analysis/execution workflow for packet fabrics."""

import json
from copy import deepcopy
from pathlib import Path
from typing import Literal

from nika.failures.rca.inventory import load_offline_net_env
from nika.net_env.clos.requirements import communication_contract
from nika.net_env.contract import TrafficSelector, ValidationReport
from nika.net_env.experiment_spec import ScenarioExperiment, ScenarioIncident
from nika.net_env.frr_validation import verify_frr_contract
from nika.net_env.utils.endpoint_network import restore_endpoint_network
from nika.utils.polling import wait_until
from nika.validation.dispatcher import VerifierDispatcher
from nika.validation.netkat.adapters import endpoints_from_model
from nika.validation.netkat.frontend import ForwardingFrontend
from nika.validation.netkat.p4 import compile_forwarding_slice
from nika.validation.netkat.verifier import NetKatVerifier, write_snapshot
from nika.workflows.validation.impact import matches_counterexample
from nika.workflows.validation.scenario_build import (
    configuration_manifest,
    validation_session,
)


def _frontend(env) -> ForwardingFrontend:
    frontend = env.forwarding_frontend()
    if frontend is None:
        raise ValueError("No supported packet-forwarding frontend for this environment")
    return frontend


def build_forwarding_experiment(
    scenario: str, *, topo_size: Literal["s", "m", "l"] = "s"
):
    """Declare endpoint communication independently of generated forwarding rules."""
    env = load_offline_net_env(scenario, topo_size=topo_size)
    model = _frontend(env).model
    healthy = communication_contract(model, scenario=scenario, topo_size=topo_size)
    endpoints = endpoints_from_model(model)
    target = next(iter(endpoints))
    failed = []
    for intent in healthy.intents:
        if (
            intent.property == "reachability"
            and intent.source
            and intent.destination
            and target
            in {
                intent.source.name,
                intent.destination.name,
            }
        ):
            intent = intent.model_copy(
                update={
                    "property": "isolation",
                    "expected": "unreachable",
                    "traffic": TrafficSelector(protocol="icmp"),
                }
            )
        failed.append(intent)
    incident = ScenarioIncident(
        name="endpoint-link-down",
        host_name=target,
        intf_name="eth0",
        requirements=healthy.model_copy(
            update={
                "contract_id": "fabric-endpoint-link-down",
                "intents": tuple(failed),
            }
        ),
    )
    return ScenarioExperiment(
        scenario=scenario,
        routing_model="netkat",
        topo_size=topo_size,
        healthy=healthy,
        incidents=(incident,),
    )


def _accepted(report):
    return (
        bool(report.results)
        and all(r.status == "passed" for r in report.results if r.intent)
        and all(s.status == "passed" for s in report.sanity)
    )


def _coverage(report: ValidationReport) -> dict:
    if report.coverage is None:
        raise ValueError("Forwarding validation report has no coverage")
    return report.coverage.model_dump()


def _check_spec(spec: ScenarioExperiment, runtime: bool) -> None:
    if (
        spec.completion
        or spec.behavior
        or spec.counterexamples
        or spec.runtime_counterexamples
        or spec.failure_checks
        or spec.runtime_requirements
    ):
        raise ValueError(
            "This packet workflow supports original packet predicates and endpoint-link incidents"
        )
    deployment = spec.deployment.model_dump(exclude_none=True)
    if deployment and deployment != {"backend": "kathara"}:
        raise ValueError(
            "This packet workflow supports the existing Kathara deployment only"
        )
    if runtime and any(
        i.property == "waypoint"
        for c in (spec.healthy, *(x.requirements for x in spec.incidents))
        for i in c.intents
    ):
        raise ValueError(
            "Native waypoint identity mapping is not supported for packet fabrics yet"
        )


def _check_incidents(spec: ScenarioExperiment, endpoints) -> None:
    contracts = {
        "healthy": spec.healthy,
        **{i.name: i.requirements for i in spec.incidents},
    }
    if len(contracts) != len(spec.incidents) + 1 or any(
        c.scenario != spec.scenario or not c.intents for c in contracts.values()
    ):
        raise ValueError(
            "Operating states need unique names and nonempty original requirements for this scenario"
        )
    for incident in spec.incidents:
        if (
            incident.host_name not in endpoints
            or incident.intf_name != "eth0"
            or incident.runtime_requirements
        ):
            raise ValueError(
                "This forwarding projection supports endpoint eth0 outages"
            )


def _counterexample(
    spec: ScenarioExperiment, output: Path, endpoints, candidate, program
):
    # Expectations follow endpoint ownership, before modifying any candidate rule.
    target = next(iter(endpoints))
    ep = endpoints[target]
    expected_ids = {
        i.id
        for i in spec.healthy.intents
        if i.property in {"reachability", "waypoint"}
        and i.destination
        and i.traffic
        and i.source
        and (
            i.destination.name == target
            or (i.traffic.round_trip and i.source.name == target)
        )
    }
    (output / "counterexample-spec.json").write_text(
        json.dumps(
            {
                "endpoint": target,
                "address": ep.address,
                "expected_failed_ids": sorted(expected_ids),
                "change": "P4 LPM withdrawal"
                if program
                else "Higher-priority OpenFlow destination drop",
            },
            indent=2,
        )
        + "\n"
    )
    mutated = deepcopy(candidate)
    if program:
        routes = mutated["switches"][ep.switch]["ipv4_lpm"]
        routes[:] = [r for r in routes if r["prefix"] != f"{ep.address}/32"]
    else:
        mutated["flows"].append(
            {
                "switch": ep.switch,
                "device_id": next(
                    f["device_id"]
                    for f in candidate["flows"]
                    if f["switch"] == ep.switch
                ),
                "table": 0,
                "priority": 55000,
                "match": f"ip,nw_dst={ep.address}",
                "actions": "drop",
            }
        )
    (output / "counterexample-candidate.json").write_text(
        json.dumps(mutated, indent=2) + "\n"
    )
    return ep, expected_ids, mutated


def _exercise_runtime(spec, output, backend, env, change, expected_ids, summary):
    def observe(name, contract):
        coverage = None

        def ready():
            nonlocal coverage
            report = verify_frr_contract(backend, contract=contract, plan=None)
            report.write(output / f"runtime-{name}.json")
            if not _accepted(report):
                return False
            coverage = _coverage(report)
            return True

        if not wait_until(ready, spec.convergence_timeout_sec):
            raise RuntimeError(f"Original predicates failed native execution: {name}")
        summary["runtime"][name] = coverage

    observe("healthy", spec.healthy)
    with change:
        observed = verify_frr_contract(backend, contract=spec.healthy, plan=None)
        observed.write(output / "runtime-missing-endpoint-route.json")
        if not matches_counterexample(observed, expected_ids):
            raise RuntimeError(
                "Native route counterexample differs from the static prediction"
            )
        summary["counterexamples"]["missing-endpoint-route"]["runtime_status"] = (
            "rejected"
        )
    observe("route-restored", spec.healthy)
    for incident in spec.incidents:
        host, interface = incident.host_name, incident.intf_name
        # The model removes this endpoint attachment. Disable its own
        # interface only; mutating the switch's packet-I/O interfaces
        # adds implementation behavior outside that fault model.
        backend.set_interface_state(host, interface, "down")
        try:
            observe(incident.name, incident.requirements)
        finally:

            def restore_endpoint(host=host, interface=interface):
                backend.set_interface_state(host, interface, "up")
                restore_endpoint_network(backend, env, host)
                return backend.get_interface_operstate(host, interface) == "up"

            if not wait_until(
                restore_endpoint,
                spec.convergence_timeout_sec,
            ):
                raise RuntimeError("Native endpoint link restoration failed")
        observe(incident.name + "-recovered", spec.healthy)


def validate_forwarding_design(spec: ScenarioExperiment, output, *, runtime=False):
    """Analyze candidates and exercise original predicates without altering startup defaults."""
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    (output / "summary.json").unlink(missing_ok=True)
    (output / "original-spec.json").write_text(spec.model_dump_json(indent=2) + "\n")
    _check_spec(spec, runtime)
    env = load_offline_net_env(spec.scenario, topo_size=spec.topo_size or "")
    frontend = _frontend(env)
    model, program = frontend.model, frontend.program
    candidate = frontend.build_candidate(model)
    (output / "candidate.json").write_text(json.dumps(candidate, indent=2) + "\n")
    network = frontend.network(model, candidate)
    if program:
        compiled = compile_forwarding_slice(program, output / "p4")
        network.metadata["compiled_forwarding_slice"] = compiled
    endpoints = network.endpoints
    _check_incidents(spec, endpoints)
    dispatcher = VerifierDispatcher([NetKatVerifier(timeout=spec.solver_timeout_sec)])
    summary = {
        "scenario": spec.scenario,
        "configuration": {
            **configuration_manifest(output, spec),
            "generator": "existing-domain-generator",
            "completion": "not-applicable: forwarding entries have no routing-parameter holes",
        },
        "assumptions": network.assumptions,
        "static": {},
        "runtime": {},
        "counterexamples": {},
    }

    def analyze(name, contract, model, *, require=True):
        snapshot = write_snapshot(model, output / name)
        report = dispatcher.run(contract, {"netkat": snapshot}, names=["netkat"])[
            "netkat"
        ]
        report.write(output / f"static-{name}.json")
        if require and not _accepted(report):
            raise RuntimeError(f"Original predicates failed static analysis: {name}")
        summary["static"][name] = _coverage(report)
        return report

    analyze("healthy", spec.healthy, network)
    for incident in spec.incidents:
        down = network.model_copy(
            update={
                "disabled_links": (
                    (incident.host_name, endpoints[incident.host_name].switch),
                )
            }
        )
        analyze(incident.name, incident.requirements, down)
    ep, expected_ids, mutated = _counterexample(
        spec, output, endpoints, candidate, program
    )
    negative = analyze(
        "missing-endpoint-route",
        spec.healthy,
        frontend.network(model, mutated),
        require=False,
    )
    if not matches_counterexample(negative, expected_ids):
        raise RuntimeError(
            "Route withdrawal must violate exactly the predeclared endpoint predicates"
        )
    summary["counterexamples"]["missing-endpoint-route"] = {
        "status": "rejected",
        "failed_ids": sorted(expected_ids),
    }
    if runtime:
        with validation_session(spec, output) as (_, _, backend):
            change = frontend.lose_route(
                backend, ep, mutated, spec.convergence_timeout_sec
            )
            _exercise_runtime(spec, output, backend, env, change, expected_ids, summary)
    summary.update(
        status="passed",
        validation_scope="static-and-runtime" if runtime else "static-only",
    )
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary
