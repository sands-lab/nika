import importlib
import inspect
import pkgutil
from typing import Dict, Type

from nika.problems.base import ProblemBase
from nika.problems.multi import MultiFaultProblem
from nika.utils.logger import system_logger

logger = system_logger

# Legacy failure IDs resolve to implementations without separate registry entries.
_PROBLEM_ALIASES: dict[str, str] = {
    "frr_service_down": "routing_service_down",
    "host_vpn_membership_missing": "wireguard_peer_key_misconfiguration",
    "link_fragmentation_disabled": "mtu_mismatch",
    "link_high_packet_corruption": "link_packet_corruption",
    "physical_link_corruption": "link_packet_corruption",
    "faulty_egress_interface": "silent_egress_packet_loss",
}


def _scenario_override(
    problem_name: str, scenario_name: str | None, release: str | None = None
) -> type[ProblemBase] | None:
    """Return a published implementation before applying current ID aliases."""
    from nika.problems.compat import PUBLISHED_RELEASES, RELEASE_010

    if problem_name == "frr_service_down" and release in PUBLISHED_RELEASES:
        from nika.problems.compat.routing import FrrDown

        return FrrDown
    if problem_name == "dns_lookup_latency" and release == RELEASE_010:
        from nika.problems.compat.v010.dns_latency import DNSLookupLatency

        return DNSLookupLatency
    if not scenario_name:
        return None
    from nika.problems.compat.v010 import (
        RELEASE_FAILURE_OVERRIDES,
        RELEASE_VERSION,
        SCENARIO_FAILURE_OVERRIDES,
    )

    override = SCENARIO_FAILURE_OVERRIDES.get((scenario_name, problem_name))
    if override is None and release == RELEASE_VERSION:
        override = RELEASE_FAILURE_OVERRIDES.get((scenario_name, problem_name))
    if override is None and release in PUBLISHED_RELEASES:
        from nika.problems.compat.attribution import (
            PublishedDeviceForwardingPacketCorruption,
            PublishedFlowRuleLoop,
            PublishedWebDoS,
        )

        override = {
            "device_forwarding_packet_corruption": PublishedDeviceForwardingPacketCorruption,
            "flow_rule_loop": PublishedFlowRuleLoop,
            "web_dos_attack": PublishedWebDoS,
        }.get(problem_name)
    return override


def resolve_problem_name(
    problem_name: str, scenario_name: str | None = None, release: str | None = None
) -> str:
    """Map a legacy failure id to the registered ``root_cause_name``."""
    if _scenario_override(problem_name, scenario_name, release) is not None:
        return problem_name
    return _PROBLEM_ALIASES.get(problem_name, problem_name)


def _register_problems() -> dict[str, type[ProblemBase]]:
    """Register single-fault problem classes keyed by root_cause_name."""
    problems: dict[str, type[ProblemBase]] = {}
    package = importlib.import_module("nika.problems")

    compat_prefix = f"{package.__name__}.compat"
    for info in pkgutil.walk_packages(package.__path__, prefix=package.__name__ + "."):
        if info.name.count(".") == package.__name__.count(".") + 1:
            continue
        # Older-release failures resolve only by explicit scenario/failure ID.
        if info.name == compat_prefix or info.name.startswith(compat_prefix + "."):
            continue

        try:
            module = importlib.import_module(info.name)
        except Exception as e:
            logger.warning(f"Failed to import {info.name}: {e}")
            continue

        try:
            members = inspect.getmembers(module, inspect.isclass)
        except Exception as e:
            logger.warning(f"Failed to inspect members of {info.name}: {e}")
            continue

        for cls_name, cls_obj in members:
            if cls_obj.__module__ != module.__name__:
                continue
            if not (
                inspect.isclass(cls_obj)
                and issubclass(cls_obj, ProblemBase)
                and cls_obj is not ProblemBase
            ):
                continue

            try:
                meta = cls_obj.META
                if meta is None:
                    continue
                root_cause_name = meta.root_cause_name
                if not root_cause_name:
                    continue
                problems[root_cause_name] = cls_obj
            except Exception as e:
                logger.warning(
                    f"Failed to register class {cls_name} in {info.name}: {e}"
                )
                continue
    return problems


_PROBLEMS: Dict[str, Type[ProblemBase]] = _register_problems()


def list_avail_problem_names() -> list[str]:
    """List all available root cause names."""
    return list(_PROBLEMS.keys())


def list_avail_problem_instances() -> dict[str, type[ProblemBase]]:
    return _PROBLEMS


def get_problem_class(
    problem_name: str,
    scenario_name: str | None = None,
    release: str | None = None,
) -> type[ProblemBase] | None:
    """Return the registered class for *problem_name*, or None.

    Legacy aliases (e.g. ``host_vpn_membership_missing``,
    ``link_fragmentation_disabled``) resolve to the current failure id.
    0.1.0-only failures resolve by ID but are never listed. ``release`` is the
    benchmark version of a release case; it selects release-scoped overrides.
    """
    override = _scenario_override(problem_name, scenario_name, release)
    if override is not None:
        return override
    resolved = resolve_problem_name(problem_name)
    if resolved in _PROBLEMS:
        return _PROBLEMS[resolved]
    from nika.problems.compat.v010 import FAILURES

    return FAILURES.get(resolved)


def compatible(problem: str, column: str, device_profile: str | None = None) -> bool:
    """Return whether ``problem`` can inject usefully on coverage ``column``."""
    cls = get_problem_class(problem)
    if cls is None:
        raise ValueError(f"Unknown problem {problem!r}")
    return cls.is_compatible(column, device_profile)


def compatible_columns(problem: str) -> list[str]:
    """Return coverage columns compatible with ``problem``."""
    from nika.net_env.net_env_pool import coverage_columns

    return [col for col in coverage_columns() if compatible(problem, col)]


def get_problem_instance(
    problem_names: list,
    scenario_name: str,
    *,
    release: str | None = None,
    **kwargs,
) -> ProblemBase:
    """Get a problem instance for the given root cause name(s)."""
    if not isinstance(problem_names, list) or len(problem_names) == 0:
        raise ValueError("problem_names should be a list of problem_names.")

    if release is None:
        release = kwargs.get("environment_release")
    resolved = [
        resolve_problem_name(name, scenario_name, release) for name in problem_names
    ]
    classes = [get_problem_class(name, scenario_name, release) for name in resolved]
    for name, cls in zip(resolved, classes, strict=True):
        if cls is None:
            raise KeyError(name)

    if release is not None:
        kwargs.setdefault("environment_release", release)
    if len(resolved) > 1:
        sub_faults = [cls(scenario_name=scenario_name, **kwargs) for cls in classes]
        return MultiFaultProblem(
            sub_faults=sub_faults,
            problem_names=resolved,
            scenario_name=scenario_name,
            **kwargs,
        )

    return classes[0](scenario_name=scenario_name, **kwargs)
