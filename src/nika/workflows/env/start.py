"""Start a network lab for one scenario and persist a new session."""

import time
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from nika.net_env.contract import (
    VALIDATION_CONTRACT_FILENAME,
    VALIDATION_RESULTS_FILENAME,
    ValidationReport,
)
from nika.net_env.probe_intent import PROBE_INTENT_METADATA_KEY
from nika.net_env.isp.bgp.config import (
    DEFAULT_BGP_MODE,
    ISP_BGP_MODES,
    normalize_bgp_mode,
)
from nika.net_env.isp.bgp.errors import BgpConfigError
from nika.net_env.isp.identity import (
    is_isp_base_topology,
    is_isp_named_special,
    is_isp_scenario,
)
from nika.net_env.isp.igp.config import (
    DEFAULT_CONSTANT_METRIC,
    DEFAULT_IGP,
    DEFAULT_METRIC_STRATEGY,
    SUPPORTED_IGPS,
    SUPPORTED_METRIC_STRATEGIES,
)
from nika.net_env.isp.profiles import (
    DEFAULT_BACKEND_FOR_ISP,
    default_device_profile,
    normalize_device_profile,
    validate_backend_profile,
)
from nika.net_env.net_env_pool import (
    get_net_env_instance,
    resolve_scenario_backend,
    resolve_scenario_id,
    scenario_containerlab_device_profiles,
    scenario_device_profiles,
    scenario_fixed_topo_size,
    resolve_scenario_topo_size,
)
from nika.net_env.verify import LabVerifyTimeoutError, verify_lab_with_retry
from nika.problems.support.polling import wait_until
from nika.run_config.loader import get_run_config
from nika.traffic.profiles import (
    TrafficProfile,
    normalize_traffic,
    start_background_traffic,
    stop_background_traffic,
)
from nika.telemetry import (
    PINGMESH,
    apply_telemetry,
    configure_telemetry,
    normalize_telemetry,
    require_telemetry_backend,
    telemetry_ready_timeout,
    telemetry_running,
)
from nika.utils.logger import (
    bind_session_dir,
    elapsed_ms,
    log_error_event,
    log_event,
    log_warning_event,
    refresh_logger,
)
from nika.utils.session import Session
from nika.utils.session_id import make_session_id
from nika.utils.session_log_summaries import (
    failed_checks_map,
    summarize_lab_verify,
)
from nika.workflows.validation.static import (
    STATIC_VALIDATION_FILENAME,
    run_static_validation,
)


def _resolve_isp_kwargs(
    scenario: str,
    *,
    topo: str | None,
    igp: str | None,
    metric_strategy: str | None,
    constant_metric: int | None,
    bgp_mode: str | None,
    rpki: bool | None = None,
    device_profile: str | None = None,
    backend: str | None = None,
) -> dict:
    """Validate ISP flags; return kwargs for ``get_net_env_instance``."""
    provided = {
        "topo": topo,
        "igp": igp,
        "metric_strategy": metric_strategy,
        "constant_metric": constant_metric,
        "bgp_mode": bgp_mode,
        "rpki": rpki,
        "device_profile": device_profile,
    }

    if is_isp_named_special(scenario):
        # Case YAML / release rows often still carry device_profile=frr (and
        # backend=kathara). Those are the baked defaults — ignore them. Reject
        # only truly conflicting protocol knobs.
        conflicts: list[str] = []
        if topo is not None:
            conflicts.append(f"topo={topo!r}")
        if igp is not None:
            conflicts.append(f"igp={igp!r}")
        if metric_strategy is not None:
            conflicts.append(f"metric_strategy={metric_strategy!r}")
        if constant_metric is not None:
            conflicts.append(f"constant_metric={constant_metric!r}")
        if bgp_mode is not None:
            conflicts.append(f"bgp_mode={bgp_mode!r}")
        if rpki is not None:
            conflicts.append(f"rpki={rpki!r}")
        if device_profile not in (None, "", "-", "frr"):
            conflicts.append(f"device_profile={device_profile!r}")
        if conflicts:
            raise ValueError(
                f"Scenario '{scenario}' uses a fixed protocol profile; omit "
                "--topo/--igp/--metric-strategy/--constant-metric/--bgp-mode/"
                f"--rpki/--device-profile (got {', '.join(conflicts)})."
            )
        return {}

    if not is_isp_base_topology(scenario):
        profile = (
            None
            if device_profile in (None, "", "-")
            else normalize_device_profile(device_profile)
        )
        native = scenario_device_profiles(scenario)
        containerlab = scenario_containerlab_device_profiles(scenario)
        protocol_flags = any(
            value is not None
            for key, value in provided.items()
            if key != "device_profile"
        )
        if protocol_flags:
            raise ValueError(
                f"Scenario '{scenario}' does not accept --topo/--igp/"
                "--metric-strategy/--constant-metric/--bgp-mode/--rpki; those "
                "flags are only valid for ISP topology scenarios (e.g. isp_abilene)."
            )
        if (
            containerlab
            and resolve_scenario_backend(
                scenario, backend=backend, default_when_ambiguous="kathara"
            )
            == "containerlab"
        ):
            if profile not in (None, *containerlab):
                raise ValueError(
                    f"Scenario '{scenario}' does not support device_profile="
                    f"{profile!r}; supported: {', '.join(containerlab)}."
                )
            return {} if profile is None else {"device_profile": profile}
        if profile not in (None, "frr", *native):
            raise ValueError(
                f"Scenario '{scenario}' does not support device_profile="
                f"{profile!r}; supported: {', '.join(('frr', *native))}."
            )
        # Native profiles deploy on Kathara; frr keeps the scenario default.
        if profile in native:
            resolve_scenario_backend(scenario, backend=backend or "kathara")
            if (backend or "kathara") != "kathara":
                raise ValueError(f"device_profile={profile!r} requires Kathara")
            return {"device_profile": profile}
        return {}

    if topo is not None:
        raise ValueError(
            f"Scenario '{scenario}' bakes topology into the scenario name; omit --topo."
        )
    if rpki:
        raise ValueError(
            "RPKI requires a named scenario "
            "(isp_abilene_ebgp_rpki or isp_geant_ebgp_rpki); omit --rpki."
        )

    resolved_backend = resolve_scenario_backend(
        scenario,
        backend=backend,
        default_when_ambiguous=DEFAULT_BACKEND_FOR_ISP,
    )
    resolved_igp = igp if igp is not None else DEFAULT_IGP
    resolved_strategy = (
        metric_strategy if metric_strategy is not None else DEFAULT_METRIC_STRATEGY
    )
    resolved_metric = (
        constant_metric if constant_metric is not None else DEFAULT_CONSTANT_METRIC
    )
    raw_bgp = bgp_mode if bgp_mode is not None else DEFAULT_BGP_MODE
    try:
        resolved_bgp = normalize_bgp_mode(raw_bgp)
    except BgpConfigError as exc:
        raise ValueError(str(exc)) from exc
    if resolved_bgp not in ISP_BGP_MODES:
        raise ValueError(
            f"Unsupported bgp_mode {resolved_bgp!r}; expected one of {ISP_BGP_MODES}."
        )
    if resolved_igp not in SUPPORTED_IGPS:
        raise ValueError(
            f"Unsupported IGP {resolved_igp!r}; expected one of {SUPPORTED_IGPS}."
        )
    if resolved_strategy not in SUPPORTED_METRIC_STRATEGIES:
        raise ValueError(
            f"Unsupported metric strategy {resolved_strategy!r}; "
            f"expected one of {SUPPORTED_METRIC_STRATEGIES}."
        )
    if resolved_metric < 1:
        raise ValueError(f"constant_metric must be >= 1, got {resolved_metric}.")

    if device_profile is None:
        resolved_profile = default_device_profile(resolved_backend)
    else:
        try:
            resolved_profile = normalize_device_profile(device_profile)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
    try:
        validate_backend_profile(resolved_backend, resolved_profile)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc

    return {
        "igp": resolved_igp,
        "metric_strategy": resolved_strategy,
        "constant_metric": resolved_metric,
        "bgp_mode": resolved_bgp,
        "rpki": False,
        "device_profile": resolved_profile,
    }


def _start_resource_monitoring(session: Session, session_id: str) -> None:
    """Attribute this lab's containers in Prometheus when observability is on.

    Monitoring is best effort: a failing exporter must not fail the deploy.
    """
    from nika.metrics.stack import start_monitoring

    try:
        if not start_monitoring():
            return
    except Exception as exc:  # noqa: BLE001 - monitoring is optional
        log_error_event(
            "observability_failed",
            f"Resource monitoring unavailable for {session_id}: {exc}",
            session_id=session_id,
            error=str(exc),
        )
        return
    session.update_session("resource_metrics", True)


def _configure_telemetry(net_env: Any, session: Session, *, scenario: str) -> None:
    """Configure wired telemetry on the devices that support it, then wait for it.

    Runs once the lab passes its checks. Devices without support stay
    unconfigured; only a configured probe or collector that does not start fails.
    """
    runtime = net_env._build_runtime()
    plan = configure_telemetry(runtime, net_env.metadata["telemetry"])
    net_env.metadata["telemetry"] = plan
    session.update_session("metadata", dict(net_env.metadata))
    for kind, info in plan["kinds"].items():
        # Devices the kind applies to; Prometheus skips hosts outside the
        # operator's domain.
        eligible = {
            name
            for name, device in plan["devices"].items()
            if kind in device.get("kinds", plan["kinds"])
        }
        log_event(
            "telemetry_configured",
            f"Telemetry {kind} configured on {len(info['versions'])} of "
            f"{len(eligible)} devices ({net_env.name})",
            scenario=scenario,
            lab_name=net_env.name,
            kind=kind,
            versions=info["versions"],
            unconfigured=sorted(eligible - set(info["versions"])),
        )
    timeout = telemetry_ready_timeout(plan)
    if not wait_until(lambda: telemetry_running(runtime, plan), timeout, interval_s=5):
        raise RuntimeError(
            f"Telemetry {sorted(plan['kinds'])} collectors or exporters are not running "
            f"after {timeout:.0f}s."
        )


def _initialize_pingmesh_latency(session: Session) -> None:
    from nika.service.pingmesh.baseline import initialize_latency_baseline

    initialize_latency_baseline(session.session_dir)
    log_event(
        "latency_verification_pending",
        "Latency evidence is not verified. Background probes continue sampling.",
        session_id=session.session_id,
    )


def start_net_env(
    scenario: str,
    topo_size: str | None,
    *,
    redeploy: bool = True,
    instance_tag: str | None = None,
    session_tag: str | None = None,
    result_dir: str | None = None,
    session_id: str | None = None,
    session_dir: str | None = None,
    topo: str | None = None,
    igp: str | None = None,
    metric_strategy: str | None = None,
    constant_metric: int | None = None,
    bgp_mode: str | None = None,
    rpki: bool | None = None,
    backend: str | None = None,
    device_profile: str | None = None,
    release: str | None = None,
    static_validation: bool | None = None,
    routing_parameters: dict | None = None,
    routing_model: str | None = None,
    routing_configs: dict[str, str] | None = None,
    telemetry: Iterable[str] | None = None,
    traffic: TrafficProfile | dict | str | None = None,
    defer_background_traffic: bool = False,
    defer_business_traffic: bool = False,
) -> str:
    """Deploy the lab for ``scenario`` and create a new runtime session.

    ``traffic`` adds a background traffic profile (:mod:`nika.traffic.profiles`)
    on top of the scenario's business workload.
    """
    from nika.remote.config import is_remote_enabled

    canonical = resolve_scenario_id(scenario)
    telemetry_kinds = normalize_telemetry(telemetry)
    traffic_profile = normalize_traffic(traffic)
    static_validation_enabled = (
        static_validation
        if static_validation is not None
        else get_run_config().nika.static_validation.enabled
    )

    if is_remote_enabled():
        if (
            routing_parameters is not None
            or routing_model is not None
            or routing_configs is not None
        ):
            raise ValueError(
                "Routing-specification deployment currently requires a local session."
            )
        from nika.remote.workflows import remote_start_net_env

        return remote_start_net_env(
            scenario,
            topo_size,
            redeploy=redeploy,
            instance_tag=instance_tag,
            session_tag=session_tag,
            result_dir=result_dir,
            session_id=session_id,
            session_dir=session_dir,
            topo=topo,
            igp=igp,
            metric_strategy=metric_strategy,
            constant_metric=constant_metric,
            bgp_mode=bgp_mode,
            rpki=rpki,
            backend=backend,
            device_profile=device_profile,
            release=release,
            static_validation=static_validation_enabled,
            telemetry=list(telemetry_kinds),
            traffic=traffic_profile.case_value() if traffic_profile else None,
            defer_background_traffic=defer_background_traffic,
            defer_business_traffic=defer_business_traffic,
        )

    size = resolve_scenario_topo_size(canonical, topo_size)
    # Fixed ISP scenarios still record s/m/l metadata for session/sampling.
    recorded_size = size if size is not None else scenario_fixed_topo_size(canonical)

    isp_kwargs = _resolve_isp_kwargs(
        canonical,
        topo=topo,
        igp=igp,
        metric_strategy=metric_strategy,
        constant_metric=constant_metric,
        bgp_mode=bgp_mode,
        rpki=rpki,
        device_profile=device_profile,
        backend=backend,
    )

    resolved_backend = resolve_scenario_backend(
        canonical,
        backend=backend,
        default_when_ambiguous="kathara",
    )
    if routing_parameters is not None:
        from nika.net_env.synthesis.parameters import RoutingParameters

        if resolved_backend not in {"kathara", "containerlab"}:
            raise ValueError(
                "Solved routing parameters require a supported local backend"
            )
        isp_kwargs["routing_parameters"] = RoutingParameters.model_validate(
            routing_parameters
        ).model_dump(mode="json")
    if routing_model is not None:
        isp_kwargs["routing_model"] = routing_model
    if routing_configs is not None:
        isp_kwargs["routing_configs"] = routing_configs
    require_telemetry_backend(telemetry_kinds, resolved_backend)

    refresh_logger()
    suffix = uuid4().hex[:6]
    tag = (
        f"{instance_tag}-{suffix}"
        if instance_tag
        else f"{datetime.now().strftime('%m%d%H%M%S')}-{suffix}"
    )
    lab_name = f"{canonical}__{tag}"
    resolved_session_id = session_id or make_session_id(
        session_tag=session_tag, suffix=suffix
    )
    net_env_kwargs: dict = {"lab_name": lab_name, **isp_kwargs}
    if release is not None:
        net_env_kwargs["environment_release"] = release
    # Do not pass topo_size into ISP labs (topology is baked into scenario ID).
    if size is not None and not is_isp_scenario(canonical):
        net_env_kwargs["topo_size"] = size
    net_env = get_net_env_instance(
        canonical, backend=resolved_backend, **net_env_kwargs
    )
    if routing_model is not None and routing_model not in net_env.ROUTING_MODELS:
        raise ValueError("Routing model does not match scenario capabilities")
    if routing_parameters is not None:
        supplied = {
            name for name, values in isp_kwargs["routing_parameters"].items() if values
        }
        if not supplied <= net_env.ROUTING_PARAMETER_KINDS:
            raise ValueError("Solved parameters do not match scenario capabilities")
    if resolved_backend == "kathara":
        net_env.load_machines()
        # k8s_lab / llmd_lab create runtime/kathara/<lab>/ before deploy so the
        # path is recorded in session metadata and cleaned up on close.
        prepare_runtime = getattr(net_env, "_prepare_runtime_files", None)
        if callable(prepare_runtime):
            prepare_runtime()
    if resolved_backend == "containerlab":
        net_env._ensure_runtime_files()
    spec = net_env.get_lab_spec()
    net_env.metadata["topology_counts"] = {
        "node_count": len(spec.nodes)
        if spec is not None
        else len(net_env.lab.machines),
        "link_count": len(net_env.get_topology()),
    }
    if telemetry_kinds:
        # Wire the telemetry network before deploy; the lab check phase later
        # configures only the devices that support it.
        net_env.metadata["telemetry"] = apply_telemetry(net_env, telemetry_kinds)

    session = Session()
    scenario_params: dict = {"lab_name": net_env.name, "backend": resolved_backend}
    if recorded_size is not None:
        scenario_params["topo_size"] = recorded_size
    if is_isp_scenario(canonical):
        scenario_params["topo"] = getattr(net_env, "topo", None)
    scenario_params.update(isp_kwargs)
    if release is not None:
        scenario_params["environment_release"] = release
    probe_intent = net_env.probe_intent()
    if probe_intent is not None:
        net_env.metadata[PROBE_INTENT_METADATA_KEY] = probe_intent.model_dump(
            mode="json"
        )
    if telemetry_kinds:
        scenario_params["telemetry"] = list(telemetry_kinds)
    if traffic_profile:
        scenario_params["traffic"] = traffic_profile.case_value()
    topology_file = getattr(net_env, "topology_file", None)
    runtime_workdir = getattr(net_env, "runtime_workdir", None)
    metadata = getattr(net_env, "metadata", None)
    if resolved_backend == "kathara":
        from nika.runtime.kathara.tap import tap_owner

        net_env.metadata["tap_owner"] = tap_owner(net_env.name)
        metadata = net_env.metadata
    session.init_session(
        session_id=resolved_session_id,
        scenario_name=canonical,
        lab_name=net_env.name,
        scenario_topo_size=recorded_size,
        scenario_params=scenario_params,
        result_dir=result_dir,
        session_dir=session_dir,
        backend=resolved_backend,
        topology_file=topology_file,
        runtime_workdir=runtime_workdir,
        metadata=metadata,
    )
    bind_session_dir(session.session_dir)
    _start_resource_monitoring(session, resolved_session_id)

    contract = net_env.get_validation_contract()
    if contract is not None:
        contract_path = contract.write(
            Path(session.session_dir) / VALIDATION_CONTRACT_FILENAME
        )
        session.update_session("validation_contract", contract_path.name)
        log_event(
            "validation_contract_created",
            f"Saved validation contract for {scenario} ({resolved_session_id})",
            scenario=scenario,
            session_id=resolved_session_id,
            contract_id=contract.contract_id,
            intent_count=len(contract.intents),
            path=str(contract_path),
        )

    try:
        env_started = time.perf_counter()
        if static_validation_enabled and contract is not None:
            static_reports = run_static_validation(
                net_env=net_env,
                contract=contract,
                artifact_dir=session.session_dir,
            )
            for verifier, report in static_reports.items():
                filename = STATIC_VALIDATION_FILENAME.format(verifier=verifier)
                session.update_session(f"validation_{verifier}", filename)
                log_event(
                    f"{verifier}_validation",
                    f"{verifier.capitalize()} validation {report.status} "
                    f"({resolved_session_id})",
                    scenario=scenario,
                    session_id=resolved_session_id,
                    verifier=verifier,
                    status=report.status,
                    coverage=report.coverage.model_dump(mode="json")
                    if report.coverage
                    else None,
                    path=str(Path(session.session_dir) / filename),
                )
                if report.status in {"failed", "error"}:
                    raise RuntimeError(
                        f"{verifier} static validation {report.status}; see {filename}"
                    )

        lab_exists = net_env.lab_exists()
        lab_reused = lab_exists and not redeploy
        from nika.net_env.utils.k8s_workload_cache import K8S_SCENARIOS, cache_scenario

        if canonical in K8S_SCENARIOS:
            cache_scenario(canonical)
        if redeploy or not lab_exists:
            # When run config selects a sandbox agent, prepare its sandbox
            # template alongside lab images (not at per-case agent start). A
            # lab-host daemon and a benchmark engine container have no agents:
            # they run on the frontend's host, which prepared the template.
            from nika.agents.sandbox.backend import prepare_configured_sandbox_templates
            from nika.benchmark_engine import is_engine_server
            from nika.remote.config import is_remote_server

            images = (
                []
                if is_remote_server() or is_engine_server()
                else prepare_configured_sandbox_templates()
            )
            from nika.net_env.utils.kathara.docker_files.docker_images import (
                ensure_nika_docker_images,
            )

            ensure_nika_docker_images(images)

            if lab_exists:
                net_env.undeploy()
            net_env.deploy()

        if hasattr(net_env, "preload_workload_images"):
            try:
                net_env.preload_workload_images()
            except Exception as preload_exc:  # noqa: BLE001 - surface then decide
                log_error_event(
                    "env_preload_failed",
                    f"Workload image preload failed for {scenario} ({net_env.name}): {preload_exc}",
                    scenario=scenario,
                    session_id=resolved_session_id,
                    lab_name=net_env.name,
                    error=str(preload_exc),
                    error_type=type(preload_exc).__name__,
                )
                # Controller startup waits for the preload signal; continuing
                # after a failed import would leave workload readiness uncertain.
                from nika.net_env.utils.k8s_workload_cache import K8S_SCENARIOS

                if canonical in K8S_SCENARIOS:
                    raise
                # Other scenarios may still pull from the network.

        if hasattr(net_env, "sync_client_hosts"):
            try:
                net_env.sync_client_hosts()
            except Exception as sync_exc:  # noqa: BLE001 - verify will retry sync
                log_error_event(
                    "env_sync_hosts_failed",
                    f"Client hosts sync failed for {scenario} ({net_env.name}): {sync_exc}",
                    scenario=scenario,
                    session_id=resolved_session_id,
                    lab_name=net_env.name,
                    error=str(sync_exc),
                    error_type=type(sync_exc).__name__,
                )

        verify_started = time.perf_counter()
        verify_result = verify_lab_with_retry(net_env)
        verify_duration_ms = elapsed_ms(verify_started)
        if verify_result is not None:
            validation_payload = (verify_result.get("details") or {}).get("validation")
            if validation_payload is not None:
                report = ValidationReport.model_validate(validation_payload)
                result_path = report.write(
                    Path(session.session_dir) / VALIDATION_RESULTS_FILENAME
                )
                session.update_session("validation_results", result_path.name)
                log_event(
                    "runtime_validation",
                    f"Runtime validation {report.status} ({resolved_session_id})",
                    scenario=scenario,
                    session_id=resolved_session_id,
                    verifier=report.verifier,
                    status=report.status,
                    validation=validation_payload,
                    path=str(result_path),
                )
            try:
                depth = get_run_config().nika.runtime_validation.depth
            except Exception:  # noqa: BLE001
                depth = "light"
            log_event(
                "env_verify",
                f"Lab verification passed for {scenario} ({net_env.name}): "
                f"{summarize_lab_verify(verify_result)}",
                scenario=scenario,
                lab_name=net_env.name,
                depth=depth,
                checks=verify_result.get("checks"),
                details=verify_result.get("details") or {},
                failed_checks=[],
                duration_ms=verify_duration_ms,
            )

        if telemetry_kinds:
            _configure_telemetry(net_env, session, scenario=scenario)

        try:
            net_env.post_deploy()
            # post_deploy may enrich metadata (e.g. kubeconfig_path); persist it.
            session.update_session("metadata", dict(net_env.metadata or {}))
        except Exception as post_deploy_exc:  # noqa: BLE001 - must not fail an otherwise-verified deploy
            log_error_event(
                "env_post_deploy_failed",
                f"Post-deploy step failed for {scenario} ({resolved_session_id}): {post_deploy_exc}",
                scenario=scenario,
                session_id=resolved_session_id,
                error=str(post_deploy_exc),
                error_type=type(post_deploy_exc).__name__,
            )

        net_env.seal_baseline()

        # Every case of a scenario carries the same traffic, so a workload
        # that does not start fails the session start.
        workload_started = time.perf_counter()
        workload = (
            net_env.start_business_workload(services_only=True)
            if defer_business_traffic
            else net_env.start_business_workload()
        )
        if workload is not None:
            log_event(
                "env_workload",
                f"Started business workload for {scenario} ({resolved_session_id}): "
                f"{len(workload.processes)} processes on {len(workload.nodes)} nodes",
                scenario=scenario,
                session_id=resolved_session_id,
                process_count=len(workload.processes),
                node_count=len(workload.nodes),
                duration_ms=elapsed_ms(workload_started),
            )
        if lab_reused:
            # The reused lab may still run an earlier session's profile.
            stop_background_traffic(net_env)
        if traffic_profile and not defer_background_traffic:
            traffic_started = time.perf_counter()
            effective, background = start_background_traffic(net_env, traffic_profile)
            log_event(
                "env_traffic",
                f"Started {traffic_profile.pattern} background traffic for "
                f"{scenario} ({resolved_session_id}): "
                f"{len(background.processes)} processes on "
                f"{len(background.nodes)} hosts",
                scenario=scenario,
                session_id=resolved_session_id,
                traffic=traffic_profile.case_value(),
                traffic_effective=effective.case_value(),
                process_count=len(background.processes),
                node_count=len(background.nodes),
                duration_ms=elapsed_ms(traffic_started),
            )
        if PINGMESH in telemetry_kinds:
            _initialize_pingmesh_latency(session)
    except BaseException as exc:
        # Session is registered before deploy; clean up so interrupted starts
        # do not leave a running lab (KeyboardInterrupt is not Exception).
        if isinstance(exc, Exception):
            event_type = (
                "env_verify_failed" if net_env.lab_exists() else "env_start_failed"
            )
            error_payload: dict = {
                "scenario": scenario,
                "backend": resolved_backend,
                "topo_size": recorded_size,
                "session_id": resolved_session_id,
                "lab_name": net_env.name,
                "error": str(exc),
                "error_type": type(exc).__name__,
                "duration_ms": elapsed_ms(env_started),
            }
            if isinstance(exc, LabVerifyTimeoutError):
                last = exc.last_result or {}
                error_payload["checks"] = last.get("checks")
                error_payload["details"] = last.get("details") or {}
                error_payload["failed_checks"] = exc.failed_checks or failed_checks_map(
                    last.get("checks")
                )
                error_payload["max_wait_sec"] = exc.max_wait_sec
                message = (
                    f"Lab verification failed for {scenario} ({resolved_session_id}): "
                    f"{summarize_lab_verify(last)}"
                )
            else:
                message = (
                    f"Failed to start network environment: {scenario} "
                    f"({resolved_session_id}): {exc}"
                )
            log_error_event(event_type, message, **error_payload)
        else:
            log_error_event(
                "env_start_interrupted",
                f"Interrupted while starting network environment: {scenario} ({resolved_session_id}): {type(exc).__name__}",
                scenario=scenario,
                backend=resolved_backend,
                topo_size=recorded_size,
                session_id=resolved_session_id,
                lab_name=net_env.name,
                error=str(exc) or type(exc).__name__,
                error_type=type(exc).__name__,
                duration_ms=elapsed_ms(env_started),
            )
        try:
            from nika.workflows.session.close import (
                close_session,
                remove_orphaned_containerlab_management_network,
            )

            # KeyboardInterrupt/SystemExit are BaseException but not Exception.
            close_status = "aborted" if not isinstance(exc, Exception) else "error"
            close_session(
                session_id=resolved_session_id,
                undeploy=True,
                status=close_status,
            )
            remove_orphaned_containerlab_management_network(
                getattr(net_env, "name", None)
            )
        except Exception as cleanup_exc:  # noqa: BLE001 - best effort
            log_warning_event(
                "env_start_cleanup_failed",
                f"Could not close session {resolved_session_id} after "
                f"failed start: {cleanup_exc}",
                session_id=resolved_session_id,
            )
            try:
                if net_env.lab_exists():
                    net_env.undeploy()
            except Exception as undeploy_exc:  # noqa: BLE001 - best effort
                log_warning_event(
                    "env_start_cleanup_failed",
                    f"Could not undeploy lab {net_env.name} after "
                    f"failed start: {undeploy_exc}",
                    lab_name=net_env.name,
                )
            try:
                from nika.workflows.session.close import (
                    remove_orphaned_containerlab_management_network,
                )

                remove_orphaned_containerlab_management_network(
                    getattr(net_env, "name", None)
                )
            except Exception:  # noqa: BLE001 - best effort
                pass
        raise

    log_event(
        "env_start",
        f"Started network environment: {scenario} (backend={resolved_backend}, size={recorded_size}) — session {resolved_session_id}, lab {net_env.name}",
        scenario=scenario,
        backend=resolved_backend,
        topo_size=recorded_size,
        session_id=resolved_session_id,
        lab_name=net_env.name,
        metadata=getattr(net_env, "metadata", None) or metadata,
        link_count=_link_count(net_env),
        duration_ms=elapsed_ms(env_started),
    )
    return resolved_session_id


def _link_count(net_env: Any) -> int | None:
    """Number of links; a Kathara collision domain with 2+ members is one link."""
    try:
        lab = getattr(net_env, "lab", None)
        if lab is not None and getattr(lab, "links", None) is not None:
            return sum(1 for link in lab.links.values() if len(link.machines) >= 2)
        return len(net_env.get_topology())
    except Exception:  # noqa: BLE001 - some labs have no static topology
        return None
