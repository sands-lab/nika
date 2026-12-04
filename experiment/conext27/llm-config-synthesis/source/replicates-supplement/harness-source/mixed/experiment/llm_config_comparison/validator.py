"""Evaluate candidates on the native NIKA environment and Batfish."""

import json
import re
import signal
import time
from contextlib import ExitStack, closing, contextmanager
from copy import copy
from dataclasses import replace
from functools import cache
from pathlib import Path
from uuid import uuid4

import docker
from docker.errors import ImageNotFound

from experiment.audit.admission import available_gib
from nika.net_env.contract import ValidationReport, ValidationResult
from nika.net_env.isp.kathara.verify import verify_isp_contract
from nika.net_env.srl_validation import verify_srl_contract
from nika.net_env.native_routers import native_platform, verify_native_router_contract
from nika.net_env.synthesis.completion import complete_routing
from nika.net_env.synthesis.requirements import resolve_routing_requirements
from nika.net_env.utils.routeros.common import (
    CONFIG_LOG_COMMAND,
    routeros_config_applied,
)
from nika.net_env.vendor_validation import (
    verify_iosxr_contract,
    verify_routeros_contract,
)
from nika.net_env.verify import exec_or_empty
from nika.validation.batfish.kathara import build_kathara_snapshot
from nika.validation.batfish.vendor_bgp import build_vendor_snapshot
from nika.workflows.validation.netlab import check_netlab_scope, generate_configs
from nika.workflows.validation.scenario import restore_link_routes

from . import clos_native, sonic
from .enterprise import key_bindings, substitute
from .routeros import preserve_routeros_next_hops
from .specs import configuration_paths, environment, incident_endpoints
from .srl import image_references, install_srl, set_srl_interface, startup_srl

SYNTAX_ERROR = re.compile(
    r"unknown command|ambiguous command|invalid input|syntax error|error processing|"
    r"failed to commit|xrapply did not succeed|configuration failed|configuration is invalid",
    re.I,
)


class HostMemoryPressure(BaseException):
    """Interrupt native checks so the current lab can be torn down."""


def wait_for_boot_memory(minimum=22):
    available = available_gib()
    while available < minimum:
        print(
            f"MemAvailable {available:.2f} GiB; waiting for {minimum} GiB", flush=True
        )
        time.sleep(15)
        available = available_gib()
    print(f"Boot admitted with MemAvailable {available:.2f} GiB", flush=True)
    return available


@contextmanager
def watch_lab_memory(result, floor=16):
    def check_memory(signum, frame):
        available = available_gib()
        result["min_memavailable_gib"] = min(result["min_memavailable_gib"], available)
        if available < floor:
            signal.setitimer(signal.ITIMER_REAL, 0)
            raise HostMemoryPressure(f"MemAvailable fell to {available:.2f} GiB")

    previous = signal.signal(signal.SIGALRM, check_memory)
    signal.setitimer(signal.ITIMER_REAL, 1, 1)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@cache
def local_image_id(reference):
    with closing(docker.from_env()) as client:
        try:
            return client.images.get(reference).id
        except ImageNotFound as exc:
            raise RuntimeError(
                f"Required local lab image is missing: {reference}"
            ) from exc


def native_configs(env):
    configs = getattr(env, "deployment_configs", {})
    return {
        node: configs[node]
        if node in configs
        else env.lab.machines[node].fs.readtext(path.lstrip("/"))
        for node, path in configuration_paths(env).items()
    }


def synthesis_backend(spec, env):
    if hasattr(env, "deploy_candidates"):
        return "netlab+nika-sonic"
    if env.backend == "containerlab" and not hasattr(env, "plan"):
        return "nika-clos-containerlab"
    if getattr(env, "sonic", False):
        return "nika-sonic"
    native = getattr(env, "native_routers", {})
    native_isis = spec.routing_model == "routeros-isp" and env.plan.igp == "isis"
    if native_isis or any(
        native_platform(profile).validation.netlab_device is None
        for profile in native.values()
    ):
        rendered = getattr(env, "deployment_configs", {})
        if not native.keys() <= rendered.keys() or not all(
            native_configs(env).values()
        ):
            raise ValueError(
                "Native rendering did not produce every router configuration"
            )
        return "nika-native"
    check_netlab_scope(spec, env)
    return "netlab"


def break_egress_ties(parameters, env=None):
    """Give equal AS-level import preferences a consistent order within an AS."""
    imports = parameters.bgp_imports
    if not imports:
        raise ValueError("A consistent egress requires completed BGP imports")
    width = len(imports) + 1
    ranked = sorted(imports, key=lambda item: (item.node, item.neighbor))
    ranked_parameters = parameters.model_copy(
        update={
            "bgp_imports": tuple(
                item.model_copy(
                    update={
                        "terms": tuple(
                            term.model_copy(
                                update={
                                    "local_preference": term.local_preference * width
                                    + offset
                                }
                            )
                            if term.local_preference is not None
                            else term
                            for term in item.terms
                        )
                    }
                )
                for offset, item in enumerate(ranked, 1)
            )
        }
    )
    if env is not None:
        # The renderer receives the refined tie-break only after the solver's
        # AS-wide coverage has been checked by the environment constructor.
        by_session = {
            (item.node, item.neighbor): item.terms
            for item in ranked_parameters.bgp_imports
        }
        env.bgp_plan = replace(
            env.bgp_plan,
            nodes=tuple(
                replace(
                    node,
                    import_policies=tuple(
                        (peer, by_session.get((node.device_name, peer), terms))
                        for peer, terms in node.import_policies
                    ),
                )
                for node in env.bgp_plan.nodes
            ),
        )
    return ranked_parameters


def synthesis(spec, env, output, *, consistent_egress=False):
    backend = synthesis_backend(spec, env)
    parameters = None
    if spec.completion is not None:
        sketch = env
        if getattr(env, "native_routers", {}):
            sketch = environment(
                spec.model_copy(
                    update={
                        "deployment": spec.deployment.model_copy(
                            update={"device_profile": None}
                        )
                    }
                )
            )
        parameters = complete_routing(
            spec, sketch, output / "netcomplete", image="nika/netcomplete:experiment"
        )
    env = environment(spec, parameters)
    if consistent_egress:
        (output / "as-level-routing-parameters.json").write_text(
            parameters.model_dump_json(indent=2)
        )
        parameters = break_egress_ties(parameters, env)
    if parameters is not None:
        (output / "routing-parameters.json").write_text(
            parameters.model_dump_json(indent=2)
        )
    if hasattr(env, "deploy_candidates"):
        from .mixed_enterprise import synthesis as render_mixed

        sketch = environment(
            spec.model_copy(
                update={
                    "deployment": spec.deployment.model_copy(
                        update={"device_profile": None, "backend": None}
                    )
                }
            ),
            parameters,
        )
        return render_mixed(spec, env, sketch, parameters, output / "netlab"), env
    if backend == "nika-native":
        configs = native_configs(env)
        if spec.scenario == "dc_clos" and hasattr(env, "model"):
            configs = {
                node: clos_native.routeros_multipath(config, env.model.ecmp_fanout)
                if env.native_routers.get(node) == "routeros"
                else config
                for node, config in configs.items()
            }
        return configs, env
    if backend == "nika-clos-containerlab":
        if env.sonic:
            return {
                node: re.sub(
                    r"(?m)^([ \t]*)address-family ipv4[ \t]*$",
                    r"\1address-family ipv4 unicast",
                    text,
                )
                for node, text in sonic.candidate_configs(env).items()
            }, env
        import yaml

        return {
            node: yaml.safe_dump(document, sort_keys=False)
            for node, document in env.routing_documents.items()
        }, env
    if backend == "nika-sonic":
        return sonic.candidate_configs(env), env
    return generate_configs(spec, env, parameters, output / "netlab"), env


def install(env, configs):
    paths = configuration_paths(env)
    if set(configs) != set(paths) or any(
        not isinstance(config, str) or not config.strip() for config in configs.values()
    ):
        raise ValueError("Provide a complete configuration for every router")
    if hasattr(env, "deploy_candidates"):
        env._rq1_sonic_configs = {node: configs[node] for node in env.providers}
        for node, path in paths.items():
            if node not in env.providers:
                env.lab.machines[node].create_file_from_string(configs[node], path)
        return {}
    if env.backend == "containerlab":
        if getattr(env, "sonic", False):
            env._rq1_sonic_configs = configs
            return {}
        return install_srl(env, configs)
    bindings = key_bindings(env)
    installed = {node: substitute(config, bindings) for node, config in configs.items()}
    for node, path in paths.items():
        machine = env.lab.machines[node]
        machine.create_file_from_string(installed[node], path)
        if path.endswith(".cfg"):
            mapping = machine.get_envs().get("XR_INTERFACES", "").split(";")
            loopback = "linux:lo,xr_name=Loopback0"
            if loopback in mapping:
                mapping.remove(loopback)
                machine.add_meta("env", "XR_INTERFACES=" + ";".join(mapping))
            startup_path = f"{node}.startup"
            startup = env.lab.fs.readtext(startup_path)
            # XR can answer commands before any configuration has been committed.
            startup = startup.replace(
                "egrep -e 'No configuration change' -e 'No such file or directory'",
                "grep -E 'No such file or directory'",
            )
            env.lab.create_file_from_string(
                startup.rstrip() + "\nprintf '%s\\n' RQ1_XR_READY\n", startup_path
            )
    env.deployment_configs = installed


def boot_probe(runtime, node, path):
    if path.endswith(".rsc"):
        output = exec_or_empty(runtime, node, CONFIG_LOG_COMMAND, timeout=20)
        try:
            ready = routeros_config_applied([(node, output)])
        except RuntimeError:
            return False, output, output
        return ready, output, ""
    if path.endswith(".cfg"):
        cmd = "cat /var/log/startup.log; /pkg/bin/xr_cli 'show running-config'"
        output = exec_or_empty(runtime, node, cmd, timeout=40)
        startup, _, running = output.partition("Building configuration")
        if running.strip() and "RQ1_XR_READY" in startup.splitlines():
            return True, output, ""
        if "ERROR: xrapply did not succeed after retries" not in startup.splitlines():
            return False, output, ""
        errors = "\n".join(
            dict.fromkeys(
                line for line in startup.splitlines() if SYNTAX_ERROR.search(line)
            )
        )
        return False, output, errors
    cmd = (
        "vtysh -C -f /etc/frr/frr.conf 2>&1 && "
        "vtysh -c 'show version' 2>&1 && echo RQ1_FRR_READY"
    )
    output = exec_or_empty(runtime, node, cmd, timeout=20)
    errors = "\n".join(
        line for line in output.splitlines() if SYNTAX_ERROR.search(line)
    )
    return "RQ1_FRR_READY" in output and not errors, output, errors


def boot(env, runtime, output, timeout):
    paths = configuration_paths(env)
    redact = {key: token for token, key in key_bindings(env).items()}
    deadline = time.monotonic() + max(timeout, getattr(env, "VERIFY_MAX_WAIT_SEC", 0))
    while True:
        observations = {
            node: boot_probe(runtime, node, path) for node, path in paths.items()
        }
        containers_ready = set(env.lab.machines) <= set(runtime.list_nodes())
        ready = containers_ready and all(item[0] for item in observations.values())
        errors = {
            node: substitute(item[2], redact)
            for node, item in observations.items()
            if item[2]
        }
        timed_out = time.monotonic() >= deadline
        if timed_out and containers_ready:
            errors.update(
                {
                    node: "Router did not finish configuration startup before the deadline."
                    for node, item in observations.items()
                    if not item[0] and node not in errors
                }
            )
        if ready or errors or timed_out:
            for node, (_, raw, _) in observations.items():
                (output / f"boot-{node}.log").write_text(substitute(raw, redact))
            return ready, errors, sum(item[0] for item in observations.values())
        time.sleep(3)


def ping_contract(spec):
    intents = tuple(
        intent
        for contract in (spec.healthy, spec.runtime_requirements)
        if contract is not None
        for intent in contract.intents
        if intent.property == "reachability" and intent.traffic.protocol == "icmp"
    )
    if not intents:
        raise ValueError("Healthy contract has no positive ICMP probes")
    return spec.healthy.model_copy(update={"intents": intents})


def runtime_observer(spec, env):
    if hasattr(env, "deploy_candidates"):
        return verify_isp_contract
    if env.backend == "containerlab" and not hasattr(env, "plan"):
        return verify_isp_contract if env.sonic else clos_native.observe_srl
    if getattr(env, "sonic", False):
        interfaces = {
            name: {design: port for port, design in router.design_names.items()}
            for name, router in env.sonic_routers.items()
        }

        def observe(runtime, *, contract, plan):
            return verify_isp_contract(
                runtime,
                contract=sonic.bind_runtime_contract(contract, interfaces),
                plan=plan,
            )

        return observe
    observer = {
        "srl-isp": verify_srl_contract,
        "iosxr-isp": verify_iosxr_contract,
        "routeros-isp": verify_routeros_contract,
    }.get(spec.routing_model, verify_isp_contract)
    if getattr(env, "native_routers", {}):
        observer = verify_native_router_contract(env, observer)
    return observer


def runtime_checks(
    spec, env, output, result, observer, *, minimum=22, floor=16, prefix=None
):
    containerlab = env.backend == "containerlab"
    mixed = hasattr(env, "deploy_candidates")
    native_clos = containerlab and not mixed and not hasattr(env, "plan")
    sonic_lab = getattr(env, "sonic", False)
    native_isp = spec.routing_model in {"iosxr-isp", "routeros-isp", "srl-isp", "sonic"}
    lab_id = uuid4().hex
    if prefix:
        run_name = f"{prefix}{lab_id[:9]}"
    elif containerlab:
        run_name = f"rq1{'son' if sonic_lab else 'v2'}{lab_id[:7]}"
    else:
        run_name = f"rq1-{lab_id[:12]}"
    env.name = run_name
    result["lab_name"] = run_name
    if mixed:
        env._ensure_runtime_files()
        images = env.images()
    elif containerlab:
        images = sonic.image_references() if sonic_lab else image_references()
        if native_clos:
            images = {images[0], *env._collect_lab_images()}
        env._ensure_runtime_files()
        if sonic_lab:
            sonic.stage_files(env, output)
    else:
        env.lab.name = run_name
        images = {machine.get_image() for machine in env.lab.machines.values()}
    runtime = env._build_runtime()
    image_ids = {image: local_image_id(image) for image in sorted(images)}
    if not containerlab:
        for machine in env.lab.machines.values():
            machine.add_meta("image", image_ids[machine.get_image()])
    (output / "lab.json").write_text(
        json.dumps(
            {
                "name": run_name,
                "hash": env.lab.hash if env.lab and not containerlab else None,
                "images": image_ids,
                "backend": env.backend,
            },
            indent=2,
        )
        + "\n"
    )

    def observe(label, contract):
        deadline = time.monotonic() + spec.convergence_timeout_sec
        while True:
            report = observer(
                runtime,
                contract=contract,
                plan=getattr(env, "plan", None) if native_isp else None,
            )
            report = preserve_routeros_next_hops(contract, report)
            report.write(output / f"runtime-{label}.json")
            if passed(report):
                return report
            if time.monotonic() >= deadline:
                if floor > 16 and any(
                    row.status == "error"
                    and re.search(
                        r"timed out|timeout|deadline exceeded", row.reason or "", re.I
                    )
                    for row in report.results
                ):
                    result["verification_timeout"] = True
                    raise RuntimeError(f"Verifier transport timed out in {label}.")
                return report
            time.sleep(3)

    def check_state(label, contract, additional):
        reports = [observe(label, contract)]
        if additional:
            reports.append(observe(f"{label}-additional", additional))
        statuses = [report_status(report) for report in reports]
        return next(
            (status for status in ("error", "failed") if status in statuses), "passed"
        )

    def set_link(node, interface, state):
        if mixed:
            env.set_link(runtime, node, interface, state)
        elif sonic_lab:
            sonic.set_interface(runtime, node, interface, state)
        elif containerlab:
            set_srl_interface(runtime, node, interface, state)
        else:
            runtime.set_interface_state(node, interface, state)
            if state == "up":
                restore_link_routes(env, runtime, node, interface)

    result["boot_memavailable_gib"] = wait_for_boot_memory(minimum)
    result["min_memavailable_gib"] = result["boot_memavailable_gib"]
    with ExitStack() as cleanup:
        cleanup.callback(env.undeploy)
        cleanup.enter_context(watch_lab_memory(result, floor))
        if mixed:
            ready, errors, running = env.deploy_candidates(output, boot_probe)
        elif sonic_lab:
            ready, errors, running = sonic.startup(env, output)
        elif native_clos:
            ready, errors, running = clos_native.startup_srl(env, output)
        elif containerlab:
            ready, errors, running = startup_srl(env, output)
        else:
            env.deploy()
            ready, errors, running = boot(
                env, runtime, output, spec.convergence_timeout_sec
            )
        result["startup_ok_routers"] = running
        result["L1"] = "passed" if ready else ("failed" if errors else "error")
        result["startup_errors"] = errors
        (output / "startup.json").write_text(
            json.dumps({"status": result["L1"], "startup_ok_routers": running}) + "\n"
        )
        if not ready:
            return
        contract = ping_contract(spec)
        report = observe("ping", contract)
        failures = {row.intent for row in report.results if row.status == "failed"}
        result["failed_ping_pairs"] = [
            {
                "source": intent.source.model_dump(mode="json", exclude_none=True),
                "destination": intent.destination.model_dump(
                    mode="json", exclude_none=True
                ),
            }
            for intent in contract.intents
            if intent.id in failures
        ]
        if passed(report):
            result["L2"] = "passed"
        elif {row.status for row in report.results} <= {
            "passed",
            "failed",
        } and failures:
            result["L2"] = "failed"
        else:
            result["L2"] = "error"
        states = {
            "healthy": check_state("healthy", spec.healthy, spec.runtime_requirements)
        }
        for incident in spec.incidents:
            endpoints = incident_endpoints(env, incident)
            try:
                for node, interface in endpoints:
                    set_link(node, interface, "down")
                states[incident.name] = check_state(
                    incident.name, incident.requirements, incident.runtime_requirements
                )
            finally:
                for node, interface in endpoints:
                    set_link(node, interface, "up")
            recovered = f"{incident.name}-recovered"
            states[recovered] = check_state(
                recovered, spec.healthy, spec.runtime_requirements
            )
        result["states"] = states
        result["L3"] = next(
            (status for status in ("error", "failed") if status in states.values()),
            "passed",
        )


def report_status(report, *, allow_unsupported=False):
    statuses = {row.status for row in report.results}
    if allow_unsupported and "unsupported" in statuses:
        statuses.remove("unsupported")
        if not statuses and report.status == "passed":
            return "unsupported"
    statuses.add(report.status)
    if statuses - {"passed", "failed"}:
        return "error"
    return "failed" if "failed" in statuses else "passed"


def passed(report):
    return report_status(report) == "passed"


def verify_snapshot(verifier, contract, snapshot):
    nodes = {path.stem for path in (snapshot.path / "configs").glob("*.cfg")}
    outside = {}
    for intent in contract.intents:
        source = intent.source
        destination = intent.destination
        origin = (
            (source.name if source.kind in {"node", "endpoint"} else source.node)
            if source
            else None
        )
        target = (
            destination.node if destination and destination.kind == "endpoint" else None
        )
        missing = {node for node in (origin, target) if node and node not in nodes}
        if missing:
            outside[intent.id] = sorted(missing)
    if not outside:
        return verifier.verify(contract, snapshot)
    scoped = contract.model_copy(
        update={
            "intents": tuple(
                intent for intent in contract.intents if intent.id not in outside
            )
        }
    )
    report = verifier.verify(scoped, snapshot)
    rows = {row.intent: row for row in report.results}
    for intent, missing in outside.items():
        rows[intent] = ValidationResult(
            intent=intent,
            verifier=report.verifier,
            status="unsupported",
            supported=False,
            reason="The snapshot omits a flow endpoint.",
            evidence={"unmodeled_nodes": missing},
            duration_ms=0,
        )
    return ValidationReport.from_results(
        contract,
        report.verifier,
        (rows[intent.id] for intent in contract.intents),
        sanity=report.sanity,
        metadata=report.metadata,
    )


def static_checks(spec, env, output, verifier, namespace):
    if verifier is None:
        return "unsupported"
    sonic_lab = getattr(env, "sonic", False)
    if hasattr(env, "deploy_candidates"):
        from .mixed_enterprise import project_static

        builder = project_static
    elif sonic_lab:
        from functools import partial

        from nika.validation.batfish.sonic import build_sonic_snapshot

        builder = partial(build_sonic_snapshot, configs=env._rq1_sonic_configs)
    elif spec.routing_model == "frr-isis":
        from nika.validation.batfish.isis import build_isis_snapshot

        builder = build_isis_snapshot
    else:
        builder = (
            build_vendor_snapshot
            if spec.routing_model == "iosxr-isp"
            else build_kathara_snapshot
        )
    native = getattr(env, "native_routers", {})
    if "iosxr" in native.values():
        # The router-only projection has no management LAN or DHCP server.
        env = copy(env)
        env.deployment_configs = {
            node: (
                re.sub(
                    r"^interface MgmtEth\S*\n(?:^[ \t].*\n)*", "", config, flags=re.M
                )
                if native.get(node) == "iosxr"
                else config
            )
            for node, config in env.deployment_configs.items()
        }
    states = [("healthy", spec.healthy, [])] + [
        (incident.name, incident.requirements, incident_endpoints(env, incident))
        for incident in spec.incidents
    ]
    statuses = []
    for label, contract, endpoints in states:
        try:
            snapshot = builder(
                env,
                contract,
                output / f"snapshot-{label}",
                shutdown=[tuple(endpoint) for endpoint in endpoints],
                routing_model=spec.routing_model,
            )
            snapshot = snapshot.model_copy(
                update={"snapshot_id": f"{namespace}-{uuid4().hex}"}
            )
            report = (
                verifier.verify(contract, snapshot)
                if sonic_lab
                else verify_snapshot(verifier, contract, snapshot)
            )
            report.write(output / f"static-{label}.json")
            statuses.append(report_status(report, allow_unsupported=True))
        except (RuntimeError, ValueError) as exc:
            (output / f"static-{label}.error").write_text(str(exc))
            statuses.append("error")
    return next(
        (status for status in ("error", "failed") if status in statuses),
        "passed" if "passed" in statuses else "unsupported",
    )


def evaluate(spec, env, configs, output: Path, verifier, namespace):
    result = dict.fromkeys(("L1", "L2", "L3", "batfish"), "not_run")
    spec = resolve_routing_requirements(spec, env)
    observer = runtime_observer(spec, env)
    startup_errors = install(env, configs)
    if startup_errors:
        result.update(
            L1="failed",
            startup_errors=startup_errors,
            startup_ok_routers=0,
            batfish="unsupported",
        )
        return result
    try:
        runtime_checks(spec, env, output, result, observer)
    except (HostMemoryPressure, RuntimeError, ValueError) as exc:
        result["runtime_error"] = str(exc)
        if exc.__cause__ is not None:
            redact = {key: token for token, key in key_bindings(env).items()}
            result["runtime_error_cause"] = substitute(str(exc.__cause__), redact)
    result["batfish"] = static_checks(spec, env, output, verifier, namespace)
    return result
