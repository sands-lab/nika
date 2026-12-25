"""Start a network lab for one scenario and persist a new session."""

from __future__ import annotations

import os
import time
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

import nika.service.lab  # noqa: F401 - register LabRuntime lab_api and semantic ops
from nika.net_env.contract import (
    VALIDATION_CONTRACT_FILENAME,
    VALIDATION_RESULTS_FILENAME,
    ValidationReport,
)
from nika.net_env.deploy_options import DeployOptions
from nika.net_env.net_env_pool import (
    get_net_env_instance,
    resolve_scenario_backend,
    resolve_scenario_id,
    resolve_scenario_topo_size,
    scenario_fixed_topo_size,
    scenario_topology,
    topology_size_kwargs,
)
from nika.net_env.net_env_pool import resolve_start_options as resolve_start_options
from nika.net_env.probe_intent import PROBE_INTENT_METADATA_KEY
from nika.net_env.verify import LabVerifyTimeoutError, verify_lab_with_retry
from nika.platforms.spec import Backend, DeviceProfile
from nika.run_config.loader import get_run_config
from nika.telemetry import (
    PINGMESH,
    normalize_telemetry,
    require_telemetry_backend,
    telemetry_ready_timeout,
)
from nika.telemetry.lifecycle import (
    apply_telemetry,
    configure_telemetry,
    telemetry_running,
)
from nika.traffic.profiles import (
    TrafficProfile,
    normalize_traffic,
    prepare_background_traffic,
    stop_background_traffic,
)
from nika.utils.logger import (
    bind_session_dir,
    elapsed_ms,
    log_error_event,
    log_event,
    log_warning_event,
    refresh_logger,
)
from nika.utils.polling import wait_until
from nika.utils.session import Session
from nika.utils.session_id import make_session_id
from nika.utils.session_log_summaries import (
    failed_checks_map,
    summarize_lab_verify,
)
from nika.validation.static import (
    STATIC_VALIDATION_FILENAME,
    run_static_validation,
)

if TYPE_CHECKING:
    from nika.net_env.base import NetworkEnvBase


class StartEnvOptions(BaseModel):
    """Typed request for starting a network environment and session."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    scenario: str
    topo_size: str | None = None
    redeploy: bool = True
    instance_tag: str | None = None
    session_tag: str | None = None
    result_dir: str | Path | None = None
    session_id: str | None = None
    session_dir: str | Path | None = None
    deploy: DeployOptions = Field(default_factory=DeployOptions)
    static_validation: bool | None = None
    routing_parameters: dict[str, Any] | None = None
    routing_model: str | None = None
    routing_configs: dict[str, str] | None = None
    telemetry: tuple[str, ...] = ()
    traffic: TrafficProfile | dict[str, Any] | str | None = None
    defer_background_traffic: bool = False
    defer_business_traffic: bool = False
    agent_session_id: str | None = None

    @field_validator("result_dir", "session_dir", mode="before")
    @classmethod
    def _coerce_path(cls, value: Any) -> Any:
        if isinstance(value, os.PathLike):
            return os.fspath(value)
        return value

    def to_start_kwargs(self) -> dict[str, Any]:
        """Keyword arguments matching :func:`start_net_env`."""
        return {
            "redeploy": self.redeploy,
            "instance_tag": self.instance_tag,
            "session_tag": self.session_tag,
            "result_dir": self.result_dir,
            "session_id": self.session_id,
            "session_dir": self.session_dir,
            **self.deploy.to_start_kwargs(),
            "static_validation": self.static_validation,
            "routing_parameters": self.routing_parameters,
            "routing_model": self.routing_model,
            "routing_configs": self.routing_configs,
            "telemetry": self.telemetry or None,
            "traffic": self.traffic,
            "defer_background_traffic": self.defer_background_traffic,
            "defer_business_traffic": self.defer_business_traffic,
            "agent_session_id": self.agent_session_id,
        }

    def to_remote_kwargs(
        self,
        *,
        static_validation: bool,
        telemetry: list[str],
        traffic: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Keyword arguments matching :func:`nika.remote.workflows.remote_start_net_env`."""
        return {
            "redeploy": self.redeploy,
            "instance_tag": self.instance_tag,
            "session_tag": self.session_tag,
            "result_dir": self.result_dir,
            "session_id": self.session_id,
            "session_dir": self.session_dir,
            **self.deploy.to_start_kwargs(),
            "static_validation": static_validation,
            "telemetry": telemetry,
            "traffic": traffic,
            "defer_background_traffic": self.defer_background_traffic,
            "defer_business_traffic": self.defer_business_traffic,
        }


def _start_resource_monitoring(session: Session, session_id: str) -> None:
    """Attribute this lab's containers in Prometheus when observability is on.

    Monitoring is best effort: a failing exporter must not fail the deploy.
    """
    from nika.execution.monitoring_hooks import start_monitoring_hook

    try:
        if not start_monitoring_hook():
            return
    except Exception as exc:  # noqa: BLE001 - monitoring is optional
        log_error_event(
            "observability_failed",
            f"Resource monitoring unavailable for {session_id}: {exc}",
            session_id=session_id,
            error=str(exc),
        )
        return
    session.update_session(resource_metrics=True)


def _configure_telemetry(net_env: Any, session: Session, *, scenario: str) -> None:
    """Configure wired telemetry on the devices that support it, then wait for it.

    Runs once the lab passes its checks. Devices without support stay
    unconfigured; only a configured probe or collector that does not start fails.
    """
    runtime = net_env.get_runtime()
    plan = configure_telemetry(runtime, net_env.metadata["telemetry"])
    net_env.metadata["telemetry"] = plan
    session.update_session(metadata=dict(net_env.metadata))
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


def _initialize_pingmesh_latency(session: Session, *, started_at: float) -> None:
    from nika.service.pingmesh.baseline import initialize_latency_baseline

    initialize_latency_baseline(session.session_dir, started_at=started_at)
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
    result_dir: str | Path | None = None,
    session_id: str | None = None,
    session_dir: str | Path | None = None,
    topo: str | None = None,
    igp: str | None = None,
    metric_strategy: str | None = None,
    constant_metric: int | None = None,
    bgp_mode: str | None = None,
    rpki: bool | None = None,
    backend: Backend | str | None = None,
    device_profile: DeviceProfile | str | None = None,
    static_validation: bool | None = None,
    routing_parameters: dict | None = None,
    routing_model: str | None = None,
    routing_configs: dict[str, str] | None = None,
    telemetry: Iterable[str] | None = None,
    traffic: TrafficProfile | dict | str | None = None,
    defer_background_traffic: bool = False,
    defer_business_traffic: bool = False,
    agent_session_id: str | None = None,
) -> str:
    """Deploy the lab for ``scenario`` and create a new runtime session.

    ``traffic`` adds a background traffic profile (:mod:`nika.traffic.profiles`)
    on top of the scenario's business workload.
    """
    return start_net_env_with_options(
        StartEnvOptions(
            scenario=scenario,
            topo_size=topo_size,
            redeploy=redeploy,
            instance_tag=instance_tag,
            session_tag=session_tag,
            result_dir=result_dir,
            session_id=session_id,
            session_dir=session_dir,
            deploy=DeployOptions(
                topo=topo,
                igp=igp,
                metric_strategy=metric_strategy,
                constant_metric=constant_metric,
                bgp_mode=bgp_mode,
                rpki=rpki,
                backend=backend,
                device_profile=device_profile,
            ),
            static_validation=static_validation,
            routing_parameters=routing_parameters,
            routing_model=routing_model,
            routing_configs=routing_configs,
            telemetry=tuple(telemetry) if telemetry is not None else (),
            traffic=traffic,
            defer_background_traffic=defer_background_traffic,
            defer_business_traffic=defer_business_traffic,
            agent_session_id=agent_session_id,
        )
    )


def start_net_env_with_options(start: StartEnvOptions) -> str:
    """Deploy the lab described by ``start`` and create a new runtime session."""
    from nika.remote.config import is_remote_enabled

    canonical = resolve_scenario_id(start.scenario)
    telemetry_kinds = normalize_telemetry(start.telemetry or None)
    traffic_profile = normalize_traffic(start.traffic)
    static_validation_enabled = (
        start.static_validation
        if start.static_validation is not None
        else get_run_config().nika.static_validation.enabled
    )

    if is_remote_enabled():
        if (
            start.routing_parameters is not None
            or start.routing_model is not None
            or start.routing_configs is not None
        ):
            raise ValueError(
                "Routing-specification deployment currently requires a local session."
            )
        from nika.remote.workflows import remote_start_net_env

        return remote_start_net_env(
            start.scenario,
            start.topo_size,
            **start.to_remote_kwargs(
                static_validation=static_validation_enabled,
                telemetry=list(telemetry_kinds),
                traffic=traffic_profile.case_value() if traffic_profile else None,
            ),
        )

    size = resolve_scenario_topo_size(canonical, start.topo_size)
    # Scenarios of a catalog topology still record s/m/l metadata for session/sampling.
    recorded_size = size if size is not None else scenario_fixed_topo_size(canonical)

    options = resolve_start_options(canonical, **start.deploy.to_start_kwargs())
    resolved_backend = resolve_scenario_backend(
        canonical,
        backend=str(start.deploy.backend) if start.deploy.backend is not None else None,
        default_when_ambiguous=Backend.KATHARA,
    )
    if start.routing_parameters is not None:
        from nika.net_env.synthesis.parameters import RoutingParameters

        if resolved_backend not in {"kathara", "containerlab"}:
            raise ValueError(
                "Solved routing parameters require a supported local backend"
            )
        options["routing_parameters"] = RoutingParameters.model_validate(
            start.routing_parameters
        ).model_dump(mode="json")
    if start.routing_model is not None:
        options["routing_model"] = start.routing_model
    if start.routing_configs is not None:
        options["routing_configs"] = start.routing_configs
    require_telemetry_backend(telemetry_kinds, resolved_backend)

    from nika.config import CLAB_RUNTIME_DIR, runtime_dir

    root = (
        CLAB_RUNTIME_DIR
        if resolved_backend == "containerlab"
        else runtime_dir() / "kathara"
    )
    max_attempts = 2 if start.session_id is None and start.session_dir is None else 1
    for attempt in range(max_attempts):
        refresh_logger()
        suffix = uuid4().hex[:6]
        tag = (
            f"{start.instance_tag}-{suffix}"
            if start.instance_tag
            else f"{datetime.now().strftime('%m%d%H%M%S')}-{suffix}"
        )
        lab_name = f"{canonical}__{tag}"
        resolved_session_id = start.session_id or make_session_id(
            session_tag=start.session_tag, suffix=suffix
        )
        net_env_kwargs: dict = {"lab_name": lab_name, **options}
        net_env_kwargs.update(topology_size_kwargs(canonical, size))
        net_env = get_net_env_instance(
            canonical, backend=resolved_backend, **net_env_kwargs
        )
        if not net_env.name:
            raise ValueError(f"Scenario {canonical!r} did not assign a lab name")
        deployment = _Deployment(
            env=net_env,
            session=Session(),
            scenario=start.scenario,
            canonical=canonical,
            session_id=resolved_session_id,
            backend=resolved_backend,
            size=recorded_size,
            telemetry=telemetry_kinds,
            traffic=traffic_profile,
            agent_session_id=start.agent_session_id,
        )
        workdir = root / net_env.name
        existed = workdir.exists()
        try:
            deployment.register(
                net_env.name, options, start.result_dir, start.session_dir
            )
        except BaseException as exc:
            # There is no registered session to close yet. Never infer ownership
            # from the session ID, which may already belong to another lab.
            from nika.execution.session_close import remove_session_runtime_workdir

            if (
                not existed
                and workdir.parent == root
                and workdir == net_env.runtime_workdir
            ):
                try:
                    remove_session_runtime_workdir(
                        {"runtime_workdir": workdir, "session_dir": start.session_dir}
                    )
                except Exception as cleanup:  # noqa: BLE001 - cleanup must not mask failure
                    exc.add_note(f"Could not remove {workdir}: {cleanup}")
            raise
        try:
            deployment.start(
                redeploy=start.redeploy,
                static=static_validation_enabled,
                defer_business=start.defer_business_traffic,
                defer_background=start.defer_background_traffic,
            )
            return resolved_session_id
        except Exception as exc:
            if (
                attempt + 1 >= max_attempts
                or "exited during startup" not in str(exc)
                or getattr(exc, "__notes__", None)
            ):
                raise
            log_warning_event(
                "env_start_retry",
                f"Redeploying {start.scenario} after container exit during startup: {exc}",
                scenario=start.scenario,
                session_id=resolved_session_id,
                lab_name=net_env.name,
            )
    raise AssertionError("unreachable")


@dataclass
class _Deployment:
    """One local session owns the lab from registration through startup."""

    env: NetworkEnvBase
    session: Session
    scenario: str
    canonical: str
    session_id: str
    backend: str
    size: str | None
    telemetry: tuple[str, ...]
    traffic: TrafficProfile | None
    agent_session_id: str | None = None

    def register(
        self,
        lab_name: str,
        options: dict,
        result_dir: str | Path | None,
        session_dir: str | Path | None,
    ) -> None:
        env, canonical = self.env, self.canonical
        telemetry, traffic = self.telemetry, self.traffic
        routing_model = options.get("routing_model")
        if routing_model is not None and routing_model not in env.ROUTING_MODELS:
            raise ValueError("Routing model does not match scenario capabilities")
        if "routing_parameters" in options:
            supplied = {
                name for name, values in options["routing_parameters"].items() if values
            }
            if not supplied <= env.ROUTING_PARAMETER_KINDS:
                raise ValueError("Solved parameters do not match scenario capabilities")
        if self.backend == "kathara":
            # Kathara caches its manager. Check the lab API before registration
            # even when an earlier deployment already connected.
            env.get_runtime().list_nodes()
            env.load_machines()
        env.prepare_runtime_files()
        spec = env.get_lab_spec()
        env.metadata["topology_counts"] = {
            "node_count": len(spec.nodes)
            if spec is not None
            else len(env.require_lab().machines),
            "link_count": len(env.get_topology()),
        }
        if telemetry:
            # Wire the telemetry network before deploy; the lab check phase later
            # configures only the devices that support it.
            env.metadata["telemetry"] = apply_telemetry(env, telemetry)

        scenario_params: dict = {"lab_name": lab_name, "backend": self.backend}
        if self.size is not None:
            scenario_params["topo_size"] = self.size
        if scenario_topology(canonical) is not None:
            scenario_params["topo"] = getattr(env, "topo", None)
        scenario_params.update(options)
        probe_intent = env.probe_intent()
        if probe_intent is not None:
            env.metadata[PROBE_INTENT_METADATA_KEY] = probe_intent.model_dump(
                mode="json"
            )
        if telemetry:
            scenario_params["telemetry"] = list(telemetry)
        if traffic:
            scenario_params["traffic"] = traffic.case_value()
        self.session.init_session(
            session_id=self.session_id,
            scenario_name=canonical,
            lab_name=lab_name,
            scenario_topo_size=self.size,
            scenario_params=scenario_params,
            result_dir=result_dir,
            session_dir=session_dir,
            backend=self.backend,
            topology_file=env.topology_file,
            runtime_workdir=env.runtime_workdir,
            metadata=env.metadata,
            agent_session_id=self.agent_session_id,
        )

    def start(
        self,
        *,
        redeploy: bool,
        static: bool,
        defer_business: bool,
        defer_background: bool,
    ) -> None:
        started = time.perf_counter()
        try:
            bind_session_dir(self.session.session_dir)
            _start_resource_monitoring(self.session, self.session_id)
            self.validate_design(static)
            reused = self.deploy(redeploy)
            self.verify()
            try:
                self.env.post_deploy()
                self.session.update_session(metadata=dict(self.env.metadata or {}))
            except Exception as exc:  # noqa: BLE001 - post_deploy failure is logged
                log_error_event(
                    "env_post_deploy_failed",
                    f"Post-deploy step failed for {self.scenario} ({self.session_id}): {exc}",
                    scenario=self.scenario,
                    session_id=self.session_id,
                    error=str(exc),
                    error_type=type(exc).__name__,
                )
            # Syslog telemetry writes logging commands into the running router
            # config, so configure it before the baseline is saved.
            if self.telemetry:
                _configure_telemetry(self.env, self.session, scenario=self.scenario)
            self.env.seal_baseline()
            self.start_traffic(
                reused=reused,
                defer_business=defer_business,
                defer_background=defer_background,
            )
            # The PingMesh fence starts after the workload, so no recorded
            # sample predates the healthy state.
            if PINGMESH in self.telemetry:
                _initialize_pingmesh_latency(self.session, started_at=time.time())
            log_event(
                "env_start",
                f"Started network environment: {self.scenario} (backend={self.backend}, size={self.size}) — session {self.session_id}, lab {self.env.name}",
                **self.context,
                metadata=self.env.metadata,
                link_count=_link_count(self.env),
                duration_ms=elapsed_ms(started),
            )
        except BaseException as exc:
            # Neither diagnostics nor a backend failure may suppress rollback.
            try:
                self.record_failure(exc, started)
            except Exception as diagnostic:  # noqa: BLE001 - diagnostic must not mask failure
                exc.add_note(f"Could not record startup failure: {diagnostic}")
            try:
                self.rollback(interrupted=not isinstance(exc, Exception))
            except Exception as cleanup:  # noqa: BLE001 - cleanup must not mask failure
                exc.add_note(f"Could not clean up session {self.session_id}: {cleanup}")
            raise

    @property
    def context(self) -> dict:
        return dict(
            scenario=self.scenario,
            backend=self.backend,
            topo_size=self.size,
            session_id=self.session_id,
            lab_name=self.env.name,
        )

    def validate_design(self, enabled: bool) -> None:
        env, session = self.env, self.session
        scenario, session_id = self.scenario, self.session_id
        contract = env.get_validation_contract()
        if contract is not None:
            contract_path = contract.write(
                Path(session.session_dir) / VALIDATION_CONTRACT_FILENAME
            )
            session.update_session(validation_contract=contract_path.name)
            log_event(
                "validation_contract_created",
                f"Saved validation contract for {scenario} ({session_id})",
                scenario=scenario,
                session_id=session_id,
                contract_id=contract.contract_id,
                intent_count=len(contract.intents),
                path=str(contract_path),
            )

        if not enabled or contract is None:
            return
        static_reports = run_static_validation(
            net_env=env,
            contract=contract,
            artifact_dir=session.session_dir,
        )
        for verifier, report in static_reports.items():
            filename = STATIC_VALIDATION_FILENAME.format(verifier=verifier)
            session.update_session(
                failure_names=None, **{f"validation_{verifier}": filename}
            )
            log_event(
                f"{verifier}_validation",
                f"{verifier.capitalize()} validation {report.status} ({session_id})",
                scenario=scenario,
                session_id=session_id,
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

    def deploy(self, redeploy: bool) -> bool:
        """Return whether the existing lab and its background traffic were reused."""
        env = self.env
        lab_exists = env.lab_exists()
        lab_reused = lab_exists and not redeploy
        if redeploy or not lab_exists:
            # When run config selects a sandbox agent, prepare its sandbox
            # template alongside lab images (not at per-case agent start). A
            # lab-host daemon and a benchmark engine container have no agents:
            # they run on the frontend's host, which prepared the template.
            from nika.execution.sandbox_hooks import prepare_sandbox_templates_hook
            from nika.utils.logger import is_engine_server, is_remote_server

            images = (
                []
                if is_remote_server() or is_engine_server()
                else prepare_sandbox_templates_hook()
            )
            from nika.net_env.utils.kathara.docker_files.docker_images import (
                ensure_nika_docker_images,
            )

            ensure_nika_docker_images(images)

            if lab_exists:
                env.undeploy()
            env.deploy()

        env.on_deployed()
        return lab_reused

    def verify(self) -> None:
        env, session = self.env, self.session
        scenario, session_id = self.scenario, self.session_id
        verify_started = time.perf_counter()
        verify_result = verify_lab_with_retry(env)
        verify_duration_ms = elapsed_ms(verify_started)
        if verify_result is None:
            return
        validation_payload = (verify_result.get("details") or {}).get("validation")
        if validation_payload is not None:
            report = ValidationReport.model_validate(validation_payload)
            result_path = report.write(
                Path(session.session_dir) / VALIDATION_RESULTS_FILENAME
            )
            session.update_session(validation_results=result_path.name)
            log_event(
                "runtime_validation",
                f"Runtime validation {report.status} ({session_id})",
                scenario=scenario,
                session_id=session_id,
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
            f"Lab verification passed for {scenario} ({env.name}): "
            f"{summarize_lab_verify(verify_result)}",
            scenario=scenario,
            lab_name=env.name,
            depth=depth,
            checks=verify_result.get("checks"),
            details=verify_result.get("details") or {},
            failed_checks=[],
            duration_ms=verify_duration_ms,
        )

    def start_traffic(
        self,
        *,
        reused: bool,
        defer_business: bool,
        defer_background: bool,
    ) -> None:
        env, scenario, session_id = self.env, self.scenario, self.session_id
        # Every case of a scenario carries the same traffic, so a workload
        # that does not start fails the session start.
        workload_started = time.perf_counter()
        workload = env.business_workload()
        if workload is not None and workload.processes:
            if defer_business:
                workload = workload.services_only()
            env.start_traffic_programs(workload)
            log_event(
                "env_workload",
                f"Started business workload for {scenario} ({session_id}): "
                f"{len(workload.processes)} processes on {len(workload.nodes)} nodes",
                scenario=scenario,
                session_id=session_id,
                process_count=len(workload.processes),
                node_count=len(workload.nodes),
                duration_ms=elapsed_ms(workload_started),
            )
        if reused:
            # The reused lab may still run an earlier session's profile.
            stop_background_traffic(env)
        traffic_profile = self.traffic
        if traffic_profile and not defer_background:
            traffic_started = time.perf_counter()
            effective, background = prepare_background_traffic(env, traffic_profile)
            env.start_traffic_programs(background)
            log_event(
                "env_traffic",
                f"Started {traffic_profile.pattern} background traffic for "
                f"{scenario} ({session_id}): "
                f"{len(background.processes)} processes on "
                f"{len(background.nodes)} hosts",
                scenario=scenario,
                session_id=session_id,
                traffic=traffic_profile.case_value(),
                traffic_effective=effective.case_value(),
                process_count=len(background.processes),
                node_count=len(background.nodes),
                duration_ms=elapsed_ms(traffic_started),
            )

    def record_failure(self, exc: BaseException, started: float) -> None:
        payload: dict[str, object] = dict(
            self.context,
            error=str(exc),
            error_type=type(exc).__name__,
            duration_ms=elapsed_ms(started),
        )
        if not isinstance(exc, Exception):
            payload["error"] = str(exc) or type(exc).__name__
            event = "env_start_interrupted"
            message = f"Interrupted while starting network environment: {self.scenario} ({self.session_id}): {type(exc).__name__}"
        else:
            event = "env_start_failed"
            with suppress(Exception):
                if self.env.lab_exists():
                    event = "env_verify_failed"
            if isinstance(exc, LabVerifyTimeoutError):
                last = exc.last_result or {}
                payload.update(
                    checks=last.get("checks"),
                    details=last.get("details") or {},
                    failed_checks=exc.failed_checks
                    or failed_checks_map(last.get("checks")),
                    max_wait_sec=exc.max_wait_sec,
                )
                message = f"Lab verification failed for {self.scenario} ({self.session_id}): {summarize_lab_verify(last)}"
            else:
                message = f"Failed to start network environment: {self.scenario} ({self.session_id}): {exc}"
        log_error_event(event, message, **payload)

    def rollback(self, *, interrupted: bool) -> None:
        from nika.execution.session_close import (
            close_session,
            needs_undeploy,
            remove_session_runtime_workdir,
            require_deployment,
        )
        from nika.runtime.containerlab.runtime import (
            remove_orphaned_containerlab_management_network,
        )

        status = "aborted" if interrupted else "error"
        store = self.session.store
        agent = self.session.agent_session_id
        directory = self.session.session_dir
        if not agent or not directory:
            return
        with store.generation_guard(self.session_id):
            try:
                close_session(
                    session_id=self.session_id,
                    undeploy=True,
                    status=status,
                    expected_agent_session_id=agent,
                    expected_session_dir=directory,
                )
            except Exception as exc:  # noqa: BLE001 - fall back only for a verified live owner
                try:
                    current = store.get_session(self.session_id)
                    require_deployment(current, self.session_id, agent, directory)
                except (OSError, ValueError):
                    return
                with suppress(Exception):
                    log_warning_event(
                        "env_start_cleanup_failed",
                        f"Could not close session {self.session_id} after failed start: {exc}",
                        session_id=self.session_id,
                    )
                if needs_undeploy(self.env, self.backend, self.session.topology_file):
                    self.env.undeploy()
                remove_session_runtime_workdir(current)
                self.session.clear_session(status=status)
            if self.backend == "containerlab":
                remove_orphaned_containerlab_management_network(self.env.name)


def _link_count(net_env: Any) -> int | None:
    """Number of links; a Kathara collision domain with 2+ members is one link."""
    try:
        lab = getattr(net_env, "lab", None)
        if lab is not None and getattr(lab, "links", None) is not None:
            return sum(1 for link in lab.links.values() if len(link.machines) >= 2)
        return len(net_env.get_topology())
    except Exception:  # noqa: BLE001 - some labs have no static topology
        return None
