"""Author one network troubleshooting task independently of an agent or run."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_serializer,
    model_validator,
)

from nika.incident import (
    HEALTHY_FAILURE,
    is_healthy_case,
    join_failure_label,
    row_failures,
)
from nika.net_env.deploy_options import DEPLOY_KEYS, OPTION_KEYS
from nika.net_env.net_env_pool import (
    resolve_scenario_id,
    resolve_scenario_topo_size,
    resolve_task_options,
    scenario_fixed_topo_size,
    scenario_selects_protocols,
    scenario_topology,
)
from nika.schedule import Schedule, normalize_schedule
from nika.task_identity import task_id_for_row
from nika.telemetry import normalize_telemetry
from nika.traffic.profiles import TrafficProfile, normalize_traffic

__all__ = [
    "Task",
    "resolve_incident",
    "task_definition",
    "validate_inject_params",
    "validate_inject_values",
]


# Accepted from callers; a constructed task holds strings.
type _Scalar = str | int | float


def resolve_incident(data: dict[str, Any]) -> tuple[list[str], Schedule | None]:
    """Resolve failure names and the schedule without requiring a complete task."""
    if "schedule" in data and data.keys() & {"failure", "failures", "inject"}:
        raise ValueError("Scheduled tasks declare failures only inside schedule.events")
    if "failures" in data and "failure" in data:
        raise ValueError("Declare either failure or failures")
    if data.get("schedule") is not None:
        plan = Schedule.model_validate(data["schedule"])
        failures = list(dict.fromkeys(e.failure for e in plan.events if e.failure))
        return failures or [HEALTHY_FAILURE], plan
    if data.get("failures") is not None:
        names = data["failures"]
        if not isinstance(names, list) or not names:
            raise ValueError("'failures' must be a non-empty list")
    elif "failure" in data:
        names = [data["failure"]]
    else:
        raise ValueError("A task requires failure, failures or schedule")
    if any(not isinstance(name, str) or not name for name in names):
        raise ValueError("Failure names must be non-empty strings")
    if len(names) != len(set(names)):
        raise ValueError("Use schedule.events to repeat a failure")
    return names, None


def validate_inject_values(params: dict[str, Any], location: str) -> None:
    """Check static parameters before string conversion can hide a malformed value."""
    for key, value in params.items():
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise ValueError(f"{location} inject must use scalar values (got {key!r})")


def validate_inject_params(
    failure: str,
    scenario: str,
    params: dict[str, Any],
    *,
    backend: str | None = None,
) -> dict[str, Any]:
    """Validate static fault parameters and return their canonical string maps."""
    resolved_failures = row_failures({"failure": failure})
    if is_healthy_case(failure):
        if params:
            raise ValueError(
                f"Healthy case {failure!r} does not accept inject parameters."
            )
        return {}
    if not params:
        raise ValueError(
            f"Missing inject parameters for {failure!r}. "
            f"Use --config with a YAML case or pass complete --set key=value flags. "
            f"Run `nika failure describe {failure}` for required fields."
        )

    from nika.failures.registry import get_failure_class

    if not resolved_failures:
        raise ValueError("A task requires a failure name")
    multiple = len(resolved_failures) > 1
    backends = None
    if multiple:
        from nika.net_env.net_env_pool import scenario_supported_backends

        backends = set(scenario_supported_backends(scenario))
        if backend:
            backends &= {backend}
        if params.keys() != set(resolved_failures):
            raise ValueError("Provide one inject mapping for each declared failure")

    normalized = {}
    for name in resolved_failures:
        piece = params[name] if multiple else params
        if not isinstance(piece, dict) or not piece:
            raise ValueError(f"Multi-fault case must provide inject.{name} mapping")
        validate_inject_values(piece, name)
        values = {str(key): str(value) for key, value in piece.items()}
        cls = get_failure_class(name)
        if cls is None:
            raise ValueError(f"Unknown failure {name!r}")
        if backends is not None and cls.supported_backends is not None:
            backends.intersection_update(cls.supported_backends)
            if not backends:
                raise ValueError(f"No common backend for {failure!r} on {scenario!r}")
        if cls.Params is None:
            raise ValueError(f"Failure {name!r} does not accept inject parameters.")
        try:
            cls.Params.model_validate(values)
        except ValidationError as exc:
            raise ValueError(
                f"Invalid or incomplete inject parameters for {name!r}: {exc}. "
                f"Run `nika failure describe {name}` for required fields."
            ) from exc
        normalized[name] = values
    return normalized if multiple else normalized[resolved_failures[0]]


class Task(BaseModel):
    """A host-side task. Only the engine constructs the agent-facing prompt.

    Declare a single failure, a list of failures, or a schedule. Omit traffic
    to run only the scenario's own workload. Runtime defaults stay out of IDs.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    scenario: str
    topo_size: str = ""
    failure: str = Field(default="", description="Failure name or 'healthy'.")
    failures: list[str] = Field(default_factory=list)
    inject: Mapping[str, _Scalar | Mapping[str, _Scalar]] = Field(default_factory=dict)
    schedule: Schedule | None = None
    traffic: TrafficProfile | None = None
    telemetry: tuple[str, ...] = ()
    igp: str | None = None
    bgp_mode: str | None = None
    rpki: bool | None = None
    backend: str | None = None
    device_profile: str | None = None
    root_causes: list[dict[str, Any]] | None = None
    root_causes_status: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _resolve(cls, data: Any) -> dict[str, Any]:
        if not isinstance(data, dict) or "scenario" not in data:
            raise ValueError("A task requires a scenario")
        scenario = resolve_scenario_id(str(data["scenario"]))
        if "workload" in data:
            raise ValueError("Benchmark cases do not accept a workload field.")
        if unknown := data.keys() - cls.model_fields.keys() - {"topo"}:
            hint = (
                ". Rename problem to failure and problems to failures"
                if unknown & {"problem", "problems"}
                else ""
            )
            raise ValueError(f"Unknown task fields: {sorted(unknown)}{hint}")
        failures, plan = resolve_incident(data)
        if plan:
            normalize_schedule(plan)
        if plan and plan.activates("background") and not data.get("traffic"):
            raise ValueError(
                "Scheduled background activation requires task-level traffic"
            )

        label = join_failure_label(failures)
        healthy = is_healthy_case(label)
        raw_inject = data.get("inject", {})
        if not isinstance(raw_inject, dict):
            raise ValueError("'inject' must be a mapping")
        causes = data.get("root_causes")
        if causes is not None and not isinstance(causes, list):
            raise ValueError("'root_causes' must be a list")
        tags: set[str] = set()
        if healthy:
            if raw_inject:
                raise ValueError(
                    f"Case {scenario}/{label} must use an empty 'inject' map"
                )
            if causes:
                raise ValueError(
                    f"Case {scenario}/{label} must not declare root_causes"
                )
            if scenario_selects_protocols(scenario):
                missing = [k for k in OPTION_KEYS if data.get(k) in (None, "", "-")]
                if missing:
                    raise ValueError(
                        f"Healthy {scenario} case requires explicit deploy options; missing {missing}"
                    )
        required_protocols = None
        if not healthy:
            from nika.failures.registry import get_failure_class

            for idx, name in enumerate(failures):
                failure = get_failure_class(name)
                if failure is not None:
                    tags.update(failure.TAGS)
                    if idx == 0:
                        required_protocols = failure.required_protocols
                else:
                    raise ValueError(f"Unknown failure {name!r}")
        size = data.get("topo_size")
        size = "" if size in ("-", "", None) else str(size)
        profile = resolve_task_options(
            scenario,
            {key: data.get(key) for key in DEPLOY_KEYS},
            topo_size=size,
            failure=failures[0],
            failure_tags=tags,
            required_protocols=required_protocols,
        )
        if scenario_topology(scenario) is not None:
            size = size or scenario_fixed_topo_size(scenario) or ""
        elif size:
            resolve_scenario_topo_size(scenario, size)

        inject = {}
        if not healthy and plan is None:
            if not raw_inject:
                raise ValueError(
                    f"Case {scenario}/{label} missing non-empty 'inject' map"
                )
            inject = validate_inject_params(
                label, scenario, raw_inject, backend=(profile or {}).get("backend")
            )
        return {
            "scenario": scenario,
            "topo_size": size,
            "failure": label,
            "failures": failures,
            "inject": inject,
            **(profile or {}),
            "schedule": plan,
            "traffic": normalize_traffic(data.get("traffic")),
            "telemetry": normalize_telemetry(data.get("telemetry")),
            "root_causes": [] if healthy else causes or None,
            "root_causes_status": None
            if healthy
            else data.get("root_causes_status") or None,
        }

    def to_row(self) -> dict[str, Any]:
        """Return the canonical catalog row for planning and identity checks."""
        healthy = is_healthy_case(self.failure)
        row: dict[str, Any] = {"scenario": self.scenario, "failure": self.failure}
        if not healthy:
            row["failures"] = list(self.failures)
        row.update(topo_size=self.topo_size, inject=deepcopy(self.inject))
        if healthy:
            row["root_causes"] = []
        for key in OPTION_KEYS:
            if (value := getattr(self, key)) is not None:
                row[key] = value
        if self.telemetry:
            row["telemetry"] = list(self.telemetry)
        if self.traffic:
            row["traffic"] = self.traffic.case_value()
        if self.schedule:
            row["schedule"] = self.schedule.case_value()
        if self.root_causes:
            row["root_causes"] = deepcopy(self.root_causes)
        if self.root_causes_status:
            row["root_causes_status"] = self.root_causes_status
        return row

    @model_serializer
    def as_definition(self) -> dict[str, Any]:
        """Serialize one complete task in the format accepted by the CLI."""
        row = self.to_row()
        return task_definition(row)

    @property
    def task_id(self) -> str:
        """The stable selector accepted by the benchmark CLI."""

        return task_id_for_row(self.to_row())


def task_definition(row: dict[str, Any]) -> dict[str, Any]:
    """Write exactly one incident field for a normalized task."""
    data = row.copy()
    if data.get("schedule") is not None:
        for key in ("failure", "failures", "inject"):
            data.pop(key, None)
    elif len(data.get("failures") or []) > 1:
        data.pop("failure", None)
    elif "failure" in data:
        data.pop("failures", None)
    return data
