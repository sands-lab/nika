"""Oracle and confusable-neighbor negative controls for release admission."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from itertools import chain
from pathlib import Path
from typing import Any

from nika.failures.rca.inventory import (
    iter_link_termination_points,
    parse_endpoint,
)
from nika.failures.registry import get_failure_class
from nika.incident import is_healthy_case, row_failures
from scripts.release_admission.confusable import neighbors
from scripts.release_admission.environment import (
    StageResult,
    admission_status,
    identity_from_row,
)
from scripts.release_admission.provenance import capture_provenance


def _live_hook(name: str, default: Any) -> Any:
    """Resolve hooks through ``live`` when tests monkeypatch ``live.<name>``."""
    facade = sys.modules.get("scripts.release_admission.live")
    if facade is not None and hasattr(facade, name):
        return getattr(facade, name)
    return default


def _stage(
    stage: str, status: str, reason: str | None = None, evidence: dict | None = None
) -> StageResult:
    return StageResult(
        stage=stage,
        status=status,  # type: ignore[arg-type]
        reason=reason,
        evidence=evidence or {},
    )


def _timed(name: str, measure: Callable[[], StageResult]) -> StageResult:
    started = datetime.now(UTC).isoformat()
    clock = time.monotonic()
    try:
        stage = measure()
    except Exception as exc:  # noqa: BLE001 - one stage records its own error
        stage = _stage(name, "fail", f"{type(exc).__name__}: {exc}"[:500])
    stage.started_at = started
    stage.duration_sec = round(time.monotonic() - clock, 1)
    return stage


def _node(endpoint: str) -> str:
    return parse_endpoint(endpoint)[0] or ""


def _run_oracle(
    session_id: str, planned: dict[str, dict[str, Any]] | None = None
) -> tuple[Path, dict[str, Any]]:
    from nika.agents.mcp_config import agent_facing_mcp_session_id, engine_gateway
    from nika.agents.oracle.agent import ORACLE_FILENAME, FaultVerdict, OracleAgent
    from nika.agents.oracle.plan import fault_plan
    from nika.benchmark_engine.protocol import GatewayRequest
    from nika.runtime.factory import resolve_backend

    class AdmissionOracle(OracleAgent):
        """Run controls without changing injection records or the agent's tools."""

        def _faults(self):
            if planned is None:
                return super()._faults()
            params = dict(self.session.scenario_params or {})
            params.setdefault("backend", resolve_backend(self.session))
            verdicts = []
            for name, inject in planned.items():
                plan = fault_plan(
                    name,
                    self.scenario_name,
                    params,
                    inject,
                )
                verdicts.append(
                    FaultVerdict(
                        name,
                        plan.playbook.finding,
                        plan.playbook.anomaly,
                        plan.root_causes,
                        playbook=plan.playbook,
                    )
                )
            return verdicts

    agent = AdmissionOracle(
        agent_facing_mcp_session_id(session_id), stream_output=False
    )
    path = Path(agent.session_dir) / ORACLE_FILENAME
    # A planned run is a control: keep the task's own Oracle result in place.
    kept = path.read_bytes() if planned is not None and path.is_file() else None
    task = getattr(agent.session, "task_description", None) or ""
    if planned is None and not task:
        raise ValueError("the session has no prepared task description")
    try:
        if kept is not None:
            path.unlink()
        with engine_gateway(session_id, agent.session_dir, GatewayRequest()):
            asyncio.run(agent.diagnose(task))
        result = json.loads(path.read_text())
    finally:
        if planned is not None:
            if kept is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(kept)

    return path, result


def _fault_summaries(result: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {key: value for key, value in fault.items() if key != "steps"}
        for fault in result.get("faults") or []
    ]


def _oracle_stage(
    session_id: str, expected_faults: set[str] | None = None
) -> StageResult:
    """Require the reference playbook to diagnose this lab through MCP."""

    def diagnose() -> StageResult:
        run_oracle = _live_hook("_run_oracle", _run_oracle)
        try:
            path, result = run_oracle(session_id)
        except ValueError as exc:
            if str(exc) == "the session has no prepared task description":
                return _stage("oracle", "no_evidence", str(exc))
            raise
        faults = result.get("faults") or []
        solved = (
            result.get("solved") is True
            and bool(faults)
            and all(fault.get("confirmed") is True for fault in faults)
            and (
                expected_faults is None
                or {fault.get("fault_type") for fault in faults} == expected_faults
            )
        )
        return _stage(
            "oracle",
            "pass" if solved else "fail",
            None if solved else "Oracle did not confirm the task from live evidence",
            {"path": str(path), "solved": solved, "faults": _fault_summaries(result)},
        )

    return _timed("oracle", diagnose)


def _negative_control_plan(
    session_id: str, planned: dict[str, dict[str, Any]], stage: str
) -> StageResult:
    """Only completed observations across every planned fault can rule them out."""

    def diagnose():
        from nika.agents.oracle.agent import _FAILED_CALL

        run_oracle = _live_hook("_run_oracle", _run_oracle)
        _, result = run_oracle(session_id, planned=planned)
        raw_faults = result.get("faults") or []
        faults = _fault_summaries(result)
        evidence = {"faults": faults}
        if (
            len(raw_faults) != len(planned)
            or {entry.get("fault_type") for entry in raw_faults} != set(planned)
            or any(
                entry.get("error") or type(entry.get("confirmed")) is not bool
                for entry in raw_faults
            )
        ):
            return _stage(stage, "no_evidence", "missing diagnosis", evidence)
        for entry in raw_faults:
            steps = [step for step in entry.get("steps", []) if step.get("evidence")]
            if not steps or any(
                type(step.get("passed")) is not bool
                or not step.get("attempts")
                or _FAILED_CALL.match(step.get("excerpt", "").lstrip())
                for step in steps
            ):
                return _stage(
                    stage,
                    "no_evidence",
                    "reference diagnosis did not complete its observations",
                    evidence,
                )
        if any(entry["confirmed"] for entry in raw_faults):
            return _stage(
                stage, "fail", "diagnosis confirmed on a negative control", evidence
            )
        return _stage(stage, "pass", evidence=evidence)

    return _timed(stage, diagnose)


def _negative_control(session_id, fault, inject, stage):
    """Only a completed observation can rule out the planned failure."""
    return _negative_control_plan(session_id, {fault: inject}, stage)


def _sham_oracle_stage(session_id, fault, inject):
    return _negative_control(session_id, fault, inject, "sham_oracle")


def _multi_sham_oracle_stage(
    session_id: str, planned: dict[str, dict[str, Any]]
) -> StageResult:
    return _negative_control_plan(session_id, planned, "sham_oracle")


def _confusable_plans(
    fault: str, identity: Any, scenario_params: dict[str, Any], net_env: Any, shared=()
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Inject params of each look-alike failure, aimed where ``fault`` was injected."""
    from nika.failures.support.benchmark_targets import NoValidTargetError, role_nodes
    from nika.platforms.fault_ops import (
        target_nodes,
        unsupported_native_targets,
    )
    from nika.workflows.benchmark.inject_enumerate import enumerate_inject_params
    from nika.workflows.benchmark.inject_resolve import (
        resolve_inject_params,
        validate_benchmark_case,
    )

    deploy_options = {
        key: getattr(identity, key, None) or scenario_params.get(key)
        for key in ("igp", "bgp_mode", "backend", "device_profile")
        if getattr(identity, key, None) or scenario_params.get(key)
    }
    if getattr(identity, "rpki", None):
        deploy_options["rpki"] = identity.rpki.lower() == "true"
    topo_size = identity.topo_size or str(getattr(net_env, "topo_size", "") or "")
    planned: dict[str, dict[str, Any]] = {}
    skipped: dict[str, str] = {}
    for other in neighbors(fault):
        if other in shared:
            continue
        cls = get_failure_class(other)
        if cls is None:
            skipped[other] = "Failure is not registered."
            continue
        if not cls.is_compatible(
            identity.scenario,
            deploy_options.get("device_profile"),
            backend=deploy_options.get("backend"),
        ):
            skipped[other] = "Failure is not supported on this deployment."
            continue
        str_isp_options: dict[str, str] | None = (
            {k: str(v) for k, v in deploy_options.items() if v is not None}
            if deploy_options
            else None
        )
        try:
            base = resolve_inject_params(
                other,
                identity.scenario,
                topo_size,
                deploy_options=str_isp_options,
                net_env=net_env,
            )
        except NoValidTargetError as exc:
            skipped[other] = str(exc)
            continue
        fields = cls.Params.model_fields if cls.Params is not None else {}
        aimed = {
            **base,
            **{key: value for key, value in identity.inject.items() if key in fields},
        }
        # Device and link faults use different field names for the same
        # attachment. Aim both playbooks at that attachment, not two defaults.
        if "forwarding_device" in identity.inject and "host_name" in fields:
            aimed["host_name"] = identity.inject["forwarding_device"]
        if "host_name" in identity.inject and "forwarding_device" in fields:
            target = identity.inject["host_name"]
            port = identity.inject.get("intf_name")
            forwarding = set(net_env.routers or []) | set(net_env.switches or [])
            if target in forwarding:
                aimed["forwarding_device"] = target
            else:
                for _, ends in iter_link_termination_points(net_env):
                    if f"{target}:{port}" not in ends:
                        continue
                    for end in ends:
                        node, intf = parse_endpoint(str(end))
                        if node in forwarding:
                            aimed.update(forwarding_device=node, intf_name=intf)
                            break

        options = enumerate_inject_params(
            other,
            identity.scenario,
            topo_size,
            deploy_options=str_isp_options,
            net_env=net_env,
        )
        # A control-plane object has no host_name to copy. Prefer a legal
        # target directly attached to its control node over an unrelated leaf.
        control = identity.inject.get("control_node")
        nearby = []
        if control and "host_name" in fields and "host_name" not in identity.inject:
            attached = {
                _node(ep)
                for _, ends in iter_link_termination_points(net_env)
                if control in map(_node, ends)
                for ep in ends
            }
            nearby = [p for p in options if p.get("host_name") in attached]
        roles = {
            node
            for row in (base, *options)
            for target in target_nodes(row)
            for node in role_nodes(net_env, target)
        }
        if not set(target_nodes(aimed)) <= roles:
            aimed = base
        validate_target = getattr(cls, "validate_confusable_target", None)
        for params in chain(nearby, (aimed, base), options):
            unsupported = unsupported_native_targets(cls, net_env, target_nodes(params))
            if unsupported:
                skipped[other] = f"No native implementation for {unsupported}"
                continue
            try:
                if validate_target:
                    validate_target(net_env, params)
                validate_benchmark_case(
                    identity.scenario,
                    other,
                    params,
                    topo_size,
                    deploy_options=str_isp_options,
                    net_env=net_env,
                )
            except ValueError as exc:
                skipped[other] = str(exc)
                continue
            planned[other] = params
            skipped.pop(other, None)
            break
    return planned, skipped


def load_neighbor_environment(row):
    from nika.failures.rca.inventory import load_offline_net_env
    from scripts.release_admission.environment import deployment_options

    options = {k: v for k, v in deployment_options(row).items() if k != "release"}
    return load_offline_net_env(row["scenario"], **options), options


def neighbor_rows(row, shared=()):
    """Resolve concrete look-alike deployments for one reference diagnosis."""
    if len(row_failures(row)) > 1:
        return [], {
            "multi_fault": "Confusable neighbor controls are not applicable to multi-fault tasks"
        }
    identity = identity_from_row(row)
    if is_healthy_case(identity.fault) or not set(neighbors(identity.fault)).difference(
        shared
    ):
        return [], {}
    env, options = load_neighbor_environment(row)
    plans, skipped = _confusable_plans(identity.fault, identity, options, env, shared)
    return [
        {**row, "failure": fault, "inject": params} for fault, params in plans.items()
    ], skipped


def cross_observation(session_id, source):
    identity = identity_from_row(source)
    return _negative_control(
        session_id, identity.fault, identity.inject, "neighbor_oracle"
    )


def _observe_fallback_sources(
    sources: list[tuple[str, dict[str, Any]]], target: dict[str, Any]
) -> dict[str, StageResult]:
    """Deploy ``target`` once and evaluate ``cross_observation`` for every source."""
    from nika.execution.fault_inject import inject_prepared_failure, prepare_failure
    from nika.utils.session import Session
    from scripts.release_admission import live

    deploy_ctx = _live_hook("deployed", live.deployed)
    lab_stage = _live_hook("_lab_stage", live._lab_stage)
    traffic_stage = _live_hook("_traffic_stage", live._traffic_stage)
    cross_fn = _live_hook("cross_observation", cross_observation)

    with deploy_ctx(target) as sid:
        session = Session().load_running_session(session_id=sid)
        fault = target["failure"]
        params = target["inject"]
        prepared = prepare_failure(session, [fault], params)
        provenance = capture_provenance(sid, prepared.failure.runtime)
        if (
            target.get("traffic")
            and traffic_stage(session, target["traffic"]).status != "pass"
        ):
            failed = _stage(
                "neighbor_oracle", "no_evidence", "Look-alike workload did not start"
            )
            return {key: failed.model_copy(deep=True) for key, _ in sources}
        baseline = lab_stage("baseline_lab", prepared.failure.net_env)
        if baseline.status != "pass":
            failed = _stage(
                "neighbor_oracle",
                "fail",
                "look-alike baseline failed",
                baseline.model_dump(),
            )
            return {key: failed.model_copy(deep=True) for key, _ in sources}
        verified = inject_prepared_failure(
            session, [fault], prepared, param_overrides=params
        )
        if not verified or verified.get("verified") is not True:
            failed = _stage("neighbor_oracle", "fail", "look-alike injection failed")
            return {key: failed.model_copy(deep=True) for key, _ in sources}
        outcomes: dict[str, StageResult] = {}
        for source_key, source_row in sources:
            stage = cross_fn(sid, source_row)
            outcomes[source_key] = stage
        completed_at = datetime.now(UTC).isoformat()
        provenance.completed_at = completed_at
        dumped_prov = provenance.model_dump()
        for stage in outcomes.values():
            stage.evidence["provenance"] = dict(dumped_prov)
        return outcomes


def fallback_check(source, target):
    source_key = identity_from_row(source).key()
    return _observe_fallback_sources([(source_key, source)], target)[source_key]


def run_fallback_batch(
    requests: list[tuple[str, dict[str, Any], dict[str, Any]]],
) -> dict[tuple[str, str], StageResult]:
    """Deduplicate identical fallback targets across multiple sources in a shard.

    Each entry in ``requests`` is ``(request_id, source_row, target_row)``.
    Returns ``{(request_id, target_key): StageResult}``.
    """
    grouped: dict[str, tuple[dict[str, Any], list[tuple[str, dict[str, Any]]]]] = {}
    order: list[str] = []
    for request_id, source_row, target_row in requests:
        target_key = identity_from_row(target_row).key()
        if target_key not in grouped:
            grouped[target_key] = (target_row, [])
            order.append(target_key)
        grouped[target_key][1].append((request_id, source_row))

    results: dict[tuple[str, str], StageResult] = {}
    custom_fallback = _live_hook("fallback_check", fallback_check)
    for target_key in order:
        target_row, sources = grouped[target_key]
        if custom_fallback is not fallback_check:
            for request_id, source_row in sources:
                results[(request_id, target_key)] = _timed(
                    "neighbor_oracle",
                    lambda s=source_row, t=target_row: custom_fallback(s, t),
                )
            continue
        started = datetime.now(UTC).isoformat()
        clock = time.monotonic()
        try:
            batch_out = _observe_fallback_sources(sources, target_row)
        except Exception as exc:  # noqa: BLE001 - record failure per requesting case
            reason = f"{type(exc).__name__}: {exc}"[:500]
            batch_out = {
                req_id: _stage("neighbor_oracle", "fail", reason)
                for req_id, _ in sources
            }
        duration = round(time.monotonic() - clock, 1)
        for request_id, _ in sources:
            stage = batch_out[request_id]
            if stage.started_at is None:
                stage.started_at = started
            if stage.duration_sec is None:
                stage.duration_sec = duration
            results[(request_id, target_key)] = stage
    return results


def neighbor_stage(checks, skipped):
    if not checks:
        return _stage(
            "neighbor_oracle",
            "not_applicable",
            "no_confusable_on_scenario",
            {"skipped": skipped},
        )
    return _stage(
        "neighbor_oracle",
        admission_status([check.status for check in checks.values()]),
        evidence={
            "checks": {key: check.model_dump() for key, check in checks.items()},
            "skipped": skipped,
        },
    )
