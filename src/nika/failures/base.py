from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import wraps
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from pydantic import BaseModel, ValidationError

import nika.service.lab  # noqa: F401 - register LabRuntime lab_api and semantic ops
from nika.failures.context import init_failure
from nika.failures.rca import (
    FailureGroundTruth,
    FaultResource,
    RootCause,
    UnresolvedRootCauseError,
    node_resource,
)
from nika.incident import diagnosis_prompt
from nika.probes.results import build_verify_result
from nika.runtime.base import RuntimeCapabilityError
from nika.utils.logger import system_logger

if TYPE_CHECKING:
    from nika.failures.support.benchmark_targets import (
        InjectTargetContext,
        InjectValidationContext,
        MultiInjectContext,
    )
    from nika.failures.support.oracle import OraclePlaybook
    from nika.net_env.base import NetworkEnvBase
    from nika.runtime.base import LabRuntime


class FailureDomain(StrEnum):
    description: str

    def __new__(cls, value, description):
        obj = str.__new__(cls, value)
        obj._value_ = value
        obj.description = description
        return obj

    LINK_INTERFACE = (
        "link_interface",
        "Physical links and network interfaces",
    )
    ROUTING_CONTROL_PLANE = (
        "routing_control_plane",
        "BGP, OSPF, and MPLS control-plane computation, signaling, and adjacency",
    )
    FORWARDING_ENCAPSULATION_POLICY = (
        "forwarding_encapsulation_policy",
        "Packet forwarding, encapsulation, and data-plane policy",
    )
    SERVICE_NETWORKING = (
        "service_networking",
        "Service virtual IPs, service forwarding, and load balancing",
    )
    MANAGEMENT_ORCHESTRATION_PLANE = (
        "management_orchestration_plane",
        "Network management systems, controllers, and orchestration APIs",
    )
    ADDRESSING_NEIGHBOR_NAMING = (
        "addressing_neighbor_naming",
        "Address assignment, neighbor state, and naming services",
    )
    ENDPOINT_APPLICATION = (
        "endpoint_application",
        "Endpoint availability, resource state, and application behavior",
    )
    TRAFFIC_QUEUEING_RESOURCE = (
        "traffic_queueing_resource",
        "Traffic load, queueing, link capacity, and shared network resources",
    )
    SECURITY = (
        "security",
        "Attacks, spoofing, and poisoning",
    )


class FailureMeta(BaseModel):
    failure_domain: FailureDomain
    root_cause_name: str
    description: str


@dataclass(frozen=True, kw_only=True)
class CustomProbes:
    """Read the same signal before and after injecting a failure."""

    baseline: Callable[[Failure, BaseModel], tuple[bool, dict[str, Any]] | None]
    symptom: Callable[[Failure, BaseModel], tuple[bool, dict[str, Any]]]


class Failure:
    """Define a fault, its injection, verification and ground truth.

    Implement recover_fault on the injecting class when the change can be
    undone in place. A timed event requires verified in-place restoration.
    """

    failure_domain: ClassVar[FailureDomain | str | None] = None
    logger = system_logger
    root_cause_name: ClassVar[str] = ""
    # Historical failure IDs accepted as aliases for this failure in release revisions.
    legacy_names: ClassVar[tuple[str, ...]] = ()
    # Submission owner kind ("interface" / "link" / "node_or_k8s") when it
    # differs from the failure-domain default; must match root_cause_resources().
    root_cause_owner: ClassVar[str | None] = None
    # A distributed fault may be localized at any of its participating resources.
    root_cause_resource_match: ClassVar[Literal["all", "any"]] = "all"
    # Short meaning of the failure ID for agent ontology / registry.
    # Must not leak injection method, artifacts, or differential probe shortcuts.
    description: ClassVar[str] = ""
    symptom_desc: ClassVar[str] = ""
    Params: ClassVar[type[BaseModel] | None] = None
    META: ClassVar[FailureMeta | None] = None
    TAGS: ClassVar[list[str]] = []
    # Optional coverage-column ids when TAGS alone would match too broadly.
    # ``None`` means TAGS subset matching only. Values are column ids as in
    # ``coverage_columns`` (scenario name, or ``<scenario>/<config>``).
    COMPATIBLE_COLUMNS: ClassVar[frozenset[str] | None] = None
    # Router platforms (``device_profile``) that meet the premise of
    # ``COMPATIBLE_COLUMNS`` on every scenario they deploy, so the failure also
    # runs on those platforms outside the listed columns.
    COMPATIBLE_PLATFORMS: ClassVar[frozenset[str]] = frozenset()
    # Scenarios whose TAGS match but whose design hides the failure effect,
    # mapped to the reason.
    INCOMPATIBLE_SCENARIOS: ClassVar[dict[str, str]] = {}
    # Protocol stack (``igp`` / ``bgp_mode`` / ``rpki``) this failure needs on
    # a scenario with selectable protocols. ``None`` derives it from TAGS (``ospf`` ->
    # OSPF only, ``bgp`` -> iBGP route reflection, else the default stack). An
    # ``rpki`` profile is only deployable on named RPKI scenarios.
    required_protocols: ClassVar[dict[str, Any] | None] = None
    # Scenario capability tags required for compatibility (checked against
    # ``NetEnvSpec.effective_capabilities``). ``COMPATIBLE_PLATFORMS`` still
    # satisfies these capabilities when the platform itself provides them.
    required_scenario_capabilities: ClassVar[frozenset[str]] = frozenset()
    required_capabilities: ClassVar[tuple[str, ...] | list[str]] = ()
    # Backends the failure implements. ``containerlab`` means it has an SR Linux
    # implementation. ``None``: Kathara, plus backends whose routers have a
    # fault-operations provider (SONiC on Containerlab).
    supported_backends: ClassVar[tuple[str, ...] | list[str] | None] = None
    # Extra host Docker images an injector or probe launches outside scenario nodes.
    REQUIRED_HOST_IMAGES: ClassVar[tuple[str, ...]] = ()
    minimum_path_bdp_bytes: ClassVar[int] = 0
    # Kbit/s the path must forward for the symptom to show, such as when the
    # fault slows a flow only where the endpoint, not the path, limits it.
    # Compared with the routers' declared send cap (``interface_rate_kbps``).
    minimum_path_rate_kbps: ClassVar[int] = 0
    # Native router failure operations (``platforms/fault_ops_facets.py``)
    # this failure needs when its target is a router with a fault-operations
    # provider (IOS XR, RouterOS, SONiC).
    # ``None``: no native implementation, so targets stay on FRR/Linux nodes.
    # An empty set: the failure acts outside the router OS (for example on the
    # container interface), so every native profile can host it.
    native_router_operations: ClassVar[frozenset[str] | None] = None
    # Optional protocol whose adjacency effect this failure declares.
    effect_protocol: ClassVar[str | None] = None
    effect_property: ClassVar[str | None] = None
    # Batfish sanity check whose result proves the injected change.
    effect_required_sanity: ClassVar[str | None] = None
    # Network symptom measured during release admission (``nika.validation.symptom``):
    # the probe kind and the symptom class it expects. ``None`` means undeclared.
    symptom_probe: ClassVar[str | None] = None
    symptom_class: ClassVar[str | None] = None
    # The fault lives as a running worker, flap, or quota rather than static state.
    dynamic_artifact: ClassVar[bool] = False
    # Instance attributes recorded in session injection metadata when present.
    RECORDED_ATTRS: ClassVar[tuple[str, ...]] = ()
    # Benchmark target enumeration: swap the root-cause node within its role
    # ("node"), one row per topology link ("link"), or the canonical row only.
    BENCHMARK_TARGETS: ClassVar[Literal["node", "link", "canonical"]] = "node"
    # Target role ("bgp_originators" / "access_routers") narrowing node targets.
    BENCHMARK_TARGET_ROLE: ClassVar[str | None] = None
    # Injection requires a link with exactly two endpoints.
    BENCHMARK_POINT_TO_POINT: ClassVar[bool] = False
    # ``intf_name`` is a tunnel iface, not a topology link endpoint.
    BENCHMARK_TUNNEL_IFACE: ClassVar[bool] = False
    # Co-injected failures whose params ``coordinate_benchmark_inject`` adjusts
    # when a multi-fault case is exactly this failure plus these.
    BENCHMARK_COORDINATES: ClassVar[frozenset[str]] = frozenset()
    # Retain this fault before injecting the next fault, to record its history.
    MULTI_INJECT_DWELL_SEC: ClassVar[float] = 0.0
    # Exercise kind (``nika.traffic.workload``) of scenario business traffic the
    # symptom needs. In a scenario that declares a workload, benchmark targets
    # must be ones that traffic exercises (``symptom_workload_target``).
    SYMPTOM_WORKLOAD: ClassVar[str | None] = None
    # Background traffic profile (``nika.traffic.profiles``) that replaces the
    # environment's ``BASELINE_TRAFFIC`` in this failure's generated cases.
    # Any difference from the baseline hints at the failure class, so set it
    # only when the symptom cannot show under the baseline.
    TRAFFIC_PROFILE: ClassVar[dict[str, Any] | None] = None

    @staticmethod
    def custom_probes() -> CustomProbes | None:
        """Load a custom probe pair only when the audit or a test requests it."""
        return None

    @classmethod
    def symptom_workload_target(
        cls, inject: Mapping[str, str]
    ) -> tuple[str, ...] | None:
        """Workload target of ``inject`` for ``SYMPTOM_WORKLOAD``."""
        return None

    CONFUSABLE_WITH: tuple[str, ...] = ()

    @classmethod
    def is_compatible(
        cls,
        target: str,
        device_profile: str | None = None,
        *,
        backend: str | None = None,
    ) -> bool:
        """Return whether this failure can inject usefully on ``target``.

        Declared backend support and path BDP requirements must also fit the
        deployment. Unknown path limits still require runtime calibration.
        Without ``supported_backends`` a failure runs on Kathara, and on another
        backend only where the routers have a fault-operations provider
        (SONiC on Containerlab); SR Linux needs a declared ``containerlab``.

        Single failure/scenario compatibility predicate. ``target`` is a scenario
        id or a coverage column id (``<scenario>/<config>``). TAGS must be a
        subset of the target's effective tags, and when ``COMPATIBLE_COLUMNS`` is
        set the target must be listed, unless ``device_profile`` is one of
        ``COMPATIBLE_PLATFORMS``; a bare scenario id matches when any of its
        columns is listed.

        A native ``device_profile`` (IOS XR, RouterOS) must also be one the
        scenario declares. The deployment then keeps FRR/Linux nodes as
        targets; ``runs_on_device_profile`` says whether the failure can also
        target the profile's routers.
        """
        from nika.net_env.net_env_pool import (
            effective_capabilities,
            effective_tags,
            parse_column,
            scenario_device_profiles,
            scenario_path_bdp_limit_bytes,
            scenario_path_rate_limit_kbps,
            scenario_supported_backends,
        )
        from nika.platforms import (
            SUPPORTED_BACKEND_PROFILE_PAIRS,
            get_platform,
            profile_routes_with_frr,
            router_platform_has_provider,
        )

        platform = get_platform(device_profile)
        if (
            device_profile not in (None, "")
            and (platform is None or platform.native_kathara)
            and device_profile not in scenario_device_profiles(target.partition("/")[0])
        ):
            return False

        backends = set(scenario_supported_backends(target.partition("/")[0]))
        if backend is not None:
            backends &= {backend}
        if device_profile:
            # A router platform deploys on its own backend.
            backends &= {
                b for b, p in SUPPORTED_BACKEND_PROFILE_PAIRS if p == device_profile
            }
        if cls.supported_backends is not None:
            backends &= set(cls.supported_backends)
        elif not router_platform_has_provider(device_profile):
            # Undeclared backends mean the FRR/Linux implementation, which
            # Kathara runs; elsewhere only a router platform provider
            # (``native_router_operations``) can stand in for it.
            backends &= {"kathara"}
        if not backends:
            return False

        if cls.minimum_path_bdp_bytes:
            ceiling = scenario_path_bdp_limit_bytes(
                target.partition("/")[0], device_profile
            )
            if ceiling is not None and ceiling < cls.minimum_path_bdp_bytes:
                return False

        if cls.minimum_path_rate_kbps:
            cap = scenario_path_rate_limit_kbps(
                target.partition("/")[0], device_profile
            )
            if cap is not None and cap < cls.minimum_path_rate_kbps:
                return False

        if (
            cls.required_scenario_capabilities
            and device_profile not in cls.COMPATIBLE_PLATFORMS
            and not cls.required_scenario_capabilities.issubset(
                effective_capabilities(target)
            )
        ):
            return False
        allowed = cls.COMPATIBLE_COLUMNS
        if (
            allowed is not None
            and target not in allowed
            and target not in {parse_column(column)[0] for column in allowed}
            and device_profile not in cls.COMPATIBLE_PLATFORMS
        ):
            return False
        if target.partition("/")[0] in cls.INCOMPATIBLE_SCENARIOS:
            return False
        # A column with selectable protocols deploys one BGP mode; it must be the declared one.
        bgp_mode = (cls.required_protocols or {}).get("bgp_mode")
        if bgp_mode and parse_column(target)[1] in {"ibgp_rr", "ebgp"} - {bgp_mode}:
            return False
        tags = effective_tags(target)
        if profile_routes_with_frr(device_profile):
            # The scenario tags name its default routers; this platform's
            # routers run FRR.
            tags |= {"frr"}
        return frozenset(cls.TAGS).issubset(tags)

    @classmethod
    def runs_on_device_profile(cls, device_profile: str) -> bool:
        """Whether this failure can target a router running native ``device_profile``.

        Derived from code: the profile's ``RouterFaultOps`` provider must
        implement every operation in ``native_router_operations``.
        """
        from nika.platforms.fault_ops import failure_supports_profile

        return failure_supports_profile(cls, device_profile)

    @classmethod
    def benchmark_inject_params(cls, ctx: InjectTargetContext) -> dict[str, str]:
        """Return the canonical benchmark inject params on ``ctx.scenario``.

        Draw only from ``ctx.rng``, in a fixed order, so cases stay reproducible.
        """
        return {"host_name": ctx.host0}

    @classmethod
    def benchmark_inject_options(
        cls, ctx: InjectTargetContext, base: dict[str, str]
    ) -> list[dict[str, str]]:
        """Return legal target variants of the canonical row ``base``."""
        from nika.failures.support.benchmark_targets import (
            link_target_options,
            node_target_options,
        )

        if cls.BENCHMARK_TARGETS == "canonical":
            return [base]
        if cls.BENCHMARK_TARGETS == "link":
            return link_target_options(
                ctx, base, point_to_point=cls.BENCHMARK_POINT_TO_POINT
            )
        return node_target_options(cls, ctx, base)

    @classmethod
    def benchmark_node_targets(
        cls, ctx: InjectTargetContext, targets: list[str]
    ) -> list[str]:
        """Narrow same-role node targets (default: ``BENCHMARK_TARGET_ROLE``)."""
        if cls.BENCHMARK_TARGET_ROLE is None:
            return targets
        from nika.failures.support.benchmark_targets import role_subset

        return role_subset(
            targets, ctx.net_env.target_roles(), cls.BENCHMARK_TARGET_ROLE
        )

    @classmethod
    def benchmark_align_option(
        cls, ctx: InjectTargetContext, row: dict[str, str], field: str
    ) -> dict[str, str]:
        """Adjust a node-target row after ``field`` was swapped."""
        return row

    @classmethod
    def validate_benchmark_inject(
        cls, ctx: InjectValidationContext, inject: dict[str, str]
    ) -> None:
        """Raise ``ValueError`` when ``inject`` is not a legal target."""

    @classmethod
    def enrich_benchmark_symptom_params(
        cls, ctx: InjectTargetContext, params: dict[str, str]
    ) -> None:
        """Fill in any failure-specific symptom probe endpoints for ``params``."""

    @classmethod
    def routing_validation_handler(cls) -> Any | None:
        """Return a declarative routing-validation check handler, if supported."""
        return None

    @classmethod
    def coordinate_benchmark_inject(
        cls, ctx: MultiInjectContext, params_by_failure: dict[str, dict[str, str]]
    ) -> dict[str, dict[str, str]]:
        """Adjust co-injected params (keyed by failure) so the faults compose."""
        return params_by_failure

    net_env: NetworkEnvBase
    _runtime: LabRuntime | None = None
    inject_fault: Callable[..., object]
    verify_fault: Callable[..., dict]
    recover_fault: Callable[..., dict]

    @property
    def runtime(self) -> LabRuntime:
        if self._runtime is None:
            raise RuntimeCapabilityError(
                f"{type(self).__name__} requires a running lab."
            )
        return self._runtime

    @runtime.setter
    def runtime(self, runtime: LabRuntime | None) -> None:
        self._runtime = runtime

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if "META" not in cls.__dict__:
            domain = cls.__dict__.get("failure_domain")
            name = cls.__dict__.get("root_cause_name")
            if domain is not None and isinstance(name, str) and name:
                description = (
                    cls.__dict__.get("description")
                    or cls.__dict__.get("symptom_desc")
                    or name
                )
                cls.META = FailureMeta(
                    failure_domain=domain,
                    root_cause_name=name,
                    description=description,
                )
        method_names: tuple[
            Literal["inject_fault", "verify_fault", "recover_fault"], ...
        ] = (
            "inject_fault",
            "verify_fault",
            "recover_fault",
        )
        for method_name in method_names:
            method = cls.__dict__.get(method_name)
            if method is None or getattr(method, "_nika_capability_checked", False):
                continue

            @wraps(method)
            def checked(
                self: Failure,
                *args: Any,
                __method=method,
                __name: Literal[
                    "inject_fault", "verify_fault", "recover_fault"
                ] = method_name,
                **kwargs: Any,
            ) -> Any:
                self.check_runtime_compatible(operation=__name)
                self.check_native_targets(
                    kwargs.get("params", args[0] if args else None), operation=__name
                )
                return __method(self, *args, **kwargs)

            setattr(checked, "_nika_capability_checked", True)  # noqa: B010
            setattr(cls, method_name, checked)

    def __init__(self, scenario_name: str | None = None, **kwargs: Any) -> None:
        try:
            super().__init__()
        except TypeError:
            pass
        self.results = getattr(self, "results", {})
        self.scenario_name = scenario_name
        self._resolved_params: BaseModel | dict[str, Any] | None = None
        self.audit_state: dict[str, Any] = {}
        if scenario_name is not None or kwargs:
            self.init_runtime(scenario_name, **kwargs)

    @property
    def resolved_params(self) -> BaseModel | dict[str, Any] | None:
        """Return the last parameters resolved for this failure instance."""
        return self._resolved_params

    @classmethod
    def taxonomy_metadata(cls) -> dict[str, str]:
        """Return the benchmark taxonomy dimensions for this failure."""
        if cls.META is None:
            return {}
        return {
            key: str(value)
            for key, value in cls.META.model_dump(include={"failure_domain"}).items()
        }

    def init_runtime(self, scenario_name: str | None, **kwargs: Any) -> None:
        """Resolve and attach the network environment and runtime once."""
        self.net_env, self._runtime = init_failure(scenario_name, **kwargs)
        if self._runtime is not None:
            self.check_runtime_compatible(operation="init")

    def parse_params(
        self, params: BaseModel | dict[str, Any] | None = None, **overrides: Any
    ) -> BaseModel | None:
        """Parse raw parameter input through the failure's ``Params`` model."""
        params_class = self.Params
        if params is None:
            data: dict[str, Any] = {}
        elif params_class is not None and isinstance(params, params_class):
            if not overrides:
                self._resolved_params = params
                return params
            data = params.model_dump(exclude_unset=True)
        elif isinstance(params, BaseModel):
            data = params.model_dump(exclude_none=True)
        elif isinstance(params, dict):
            data = dict(params)
        else:
            raise TypeError(
                f"Unsupported parameter payload for {type(self).__name__}: {type(params).__name__}"
            )

        data.update(overrides)
        if params_class is None:
            if data:
                raise ValueError(
                    f"Failure '{self.root_cause_name}' does not accept parameters."
                )
            self._resolved_params = None
            return None
        try:
            parsed = params_class.model_validate(data)
        except ValidationError as exc:
            raise ValueError(
                f"Invalid or missing parameters for '{self.root_cause_name}': {exc}. "
                f"Run `nika failure describe {self.root_cause_name}` for required fields."
            ) from exc
        self._resolved_params = parsed
        return parsed

    def resolve_params(
        self, params: BaseModel | dict[str, Any] | None = None, **overrides: Any
    ) -> BaseModel | None:
        """Resolve injection parameters; subclasses may fill derived defaults."""
        return self.parse_params(params, **overrides)

    @property
    def lab_backend(self) -> str:
        return (
            self.runtime.backend if self._runtime is not None else self.net_env.backend
        )

    def root_cause_resources(self, params: Any) -> list[FaultResource]:
        """Return the mutated catalog resources for this injected fault.

        Every failure must provide an explicit mapping. Default raises so a missing
        mapping cannot silently fall back.
        """
        raise UnresolvedRootCauseError(
            f"{type(self).__name__} must implement root_cause_resources()."
        )

    def effect_intents(self, node: str, intents: list[Any]) -> list[Any]:
        """Return the declared adjacency intents on ``node`` this injection changes.

        Called after injection. The default expects every intent to change;
        a failure that touches only part of the node's sessions narrows them.
        """
        return intents

    def effect_snapshot_expectations(self) -> dict[str, Any]:
        """Return metadata the faulty Batfish snapshot checks the injected state against."""
        return {}

    def oracle_playbook(self, params: Any) -> OraclePlaybook:
        """Return the reference diagnosis path that confirms this fault.

        The oracle solver runs the steps through the diagnosis MCP tools and
        submits the root cause only when every evidence step holds. Build it
        from the templates in ``nika.failures.support.oracle``.
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not define oracle_playbook()."
        )

    def get_ground_truth(self) -> FailureGroundTruth:
        """Return detection + structured RCA ground truth."""
        params = self._resolved_params
        if params is None and self.Params is not None:
            raise UnresolvedRootCauseError(
                f"{type(self).__name__} has no resolved parameters. "
                "Call resolve_params() first."
            )
        resources = self.root_cause_resources(params)
        if not resources:
            raise UnresolvedRootCauseError(
                f"{type(self).__name__}.root_cause_resources() returned no objects."
            )
        name = self.root_cause_name
        if isinstance(name, str):
            fault_type = name
        else:
            names = list(name or [])
            if len(names) != 1:
                raise UnresolvedRootCauseError(
                    f"Expected a single fault_type on {type(self).__name__}, got {names!r}."
                )
            fault_type = names[0]
        root_causes = [
            RootCause(resource=resource, fault_type=fault_type)
            for resource in resources
        ]
        return FailureGroundTruth(
            is_anomaly=True,
            root_causes=root_causes,
            failure_domain=str(self.failure_domain or ""),
        )

    def get_task_description(self) -> str:
        """Return the agent-facing diagnostic task prompt."""
        return diagnosis_prompt(self.net_env.get_info())

    def check_native_targets(self, params: Any, *, operation: str) -> None:
        """Refuse to act on a native router that cannot run this failure.

        Without this, a failure with no native implementation would run its
        FRR/Linux commands inside an IOS XR or RouterOS container and change
        nothing. ``native_router_operations`` decides, as in generation.
        """
        from nika.platforms.fault_ops import (
            target_nodes,
            unsupported_native_targets,
        )

        net_env = getattr(self, "net_env", None)
        if net_env is None:
            return
        unsupported = unsupported_native_targets(
            type(self), net_env, target_nodes(params)
        )
        if unsupported:
            raise RuntimeCapabilityError(
                f"{type(self).__name__} cannot {operation}: native routers "
                f"{unsupported} do not implement its operations "
                f"{sorted(self.native_router_operations or ())}."
            )

    def check_runtime_compatible(
        self,
        *,
        operation: Literal["init", "inject_fault", "verify_fault", "recover_fault"],
    ) -> None:
        net_env = getattr(self, "net_env", None)
        runtime = self._runtime
        backend = getattr(net_env, "backend", None) or getattr(runtime, "backend", None)
        supported = self.supported_backends
        if supported and backend and backend not in supported:
            allowed = ", ".join(str(item) for item in supported)
            raise RuntimeCapabilityError(
                f"{type(self).__name__} cannot {operation}: backend {backend!r} is not supported. "
                f"Supported backends: {allowed}."
            )

        required = tuple(str(name) for name in self.required_capabilities)
        if (
            required
            and runtime is not None
            and hasattr(runtime, "require_capabilities")
        ):
            try:
                runtime.require_capabilities(*required)
            except RuntimeCapabilityError as exc:
                raise RuntimeCapabilityError(
                    f"{type(self).__name__} cannot {operation}: {exc}"
                ) from exc
        else:
            missing = [name for name in required if not hasattr(runtime, name)]
            if missing:
                missing_text = ", ".join(missing)
                raise RuntimeCapabilityError(
                    f"{type(self).__name__} cannot {operation}: runtime for backend {backend!r} "
                    f"lacks required capabilities: {missing_text}."
                )

    def recheck_artifact(self, params: Any) -> dict[str, Any]:
        """Read this instance's fault artifacts.

        Call this on the instance that ran ``inject_fault``. A new instance
        does not have inject-time state, and this method does not create one.
        The result reports artifact presence. It does not report a network effect.
        """
        if params is not None:
            result = self.verify_fault(params=params)
        else:
            result = self.verify_fault()
        if not isinstance(result, dict):
            return {
                "present": False,
                "fault": str(self.root_cause_name or type(self).__name__),
                "scope": "artifact",
                "evidence": {},
                "error": "verify_fault did not return a dict",
            }
        present = bool(result.get("verified"))
        details = result.get("details")
        evidence = details if isinstance(details, dict) else {"details": details}
        fault = result.get("fault_type") or self.root_cause_name
        return {
            "present": present,
            "fault": fault if isinstance(fault, str) else str(fault),
            "scope": "artifact",
            "evidence": evidence,
            "error": None if present else "fault artifact absent",
        }


class HostFailure(Failure):
    """The injection target is always a single node named by host_name."""

    def root_cause_resources(self, params: Any) -> list[FaultResource]:
        return [node_resource(params.host_name)]


__all__ = [
    "CustomProbes",
    "Failure",
    "FailureDomain",
    "FailureMeta",
    "HostFailure",
    "build_verify_result",
]
