import importlib
import inspect
import pkgutil

from nika.failures.base import Failure, FailureDomain
from nika.failures.multi import MultiFault


def _register_failures() -> dict[str, type[Failure]]:
    """Register single-fault failure classes keyed by root_cause_name."""
    failures: dict[str, type[Failure]] = {}
    # Import only declarations in the taxonomy. A broken definition must
    # never silently shrink the catalog or replace another failure.
    for domain in sorted(FailureDomain):
        package = importlib.import_module(f"nika.failures.{domain.value}")
        for info in pkgutil.walk_packages(package.__path__, package.__name__ + "."):
            module = importlib.import_module(info.name)
            for _, cls in inspect.getmembers(module, inspect.isclass):
                if cls.__module__ != info.name or not issubclass(cls, Failure):
                    continue
                if cls.META is None:
                    if cls.root_cause_name:
                        raise ValueError(f"{info.name}.{cls.__name__} has no META")
                    continue
                name = cls.META.root_cause_name
                if not name or cls.META.failure_domain != domain:
                    raise ValueError(
                        f"Invalid failure ID or domain for {info.name}.{cls.__name__}"
                    )
                if (previous := failures.get(name)) is not None and previous is not cls:
                    raise ValueError(
                        f"Duplicate failure ID {name!r} in "
                        f"{previous.__module__}.{previous.__name__} and "
                        f"{info.name}.{cls.__name__}"
                    )
                failures[name] = cls
    return failures


_FAILURES = _register_failures()


def _register_legacy_aliases(
    failures: dict[str, type[Failure]],
) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for name, cls in failures.items():
        for alias in cls.legacy_names:
            if not alias or alias in failures:
                raise ValueError(
                    f"Legacy failure alias {alias!r} on {cls.__name__} "
                    "collides with a registered failure ID"
                )
            if (previous := aliases.get(alias)) is not None and previous != name:
                raise ValueError(
                    f"Duplicate legacy failure alias {alias!r} for "
                    f"{previous!r} and {name!r}"
                )
            aliases[alias] = name
    return aliases


_LEGACY_ALIASES = _register_legacy_aliases(_FAILURES)


def resolve_failure_name(failure_name: str) -> str:
    """Map a legacy failure alias to its current canonical failure ID."""
    return _LEGACY_ALIASES.get(failure_name, failure_name)


def failure_names() -> list[str]:
    """List all available root cause names."""
    return list(_FAILURES)


def failure_classes() -> dict[str, type[Failure]]:
    """Return a snapshot of the registered failure classes keyed by root cause."""
    return _FAILURES.copy()


def get_failure_class(failure_name: str) -> type[Failure] | None:
    """Return the registered class for a failure ID, or None."""
    return _FAILURES.get(failure_name)


def compatible(failure: str, column: str, device_profile: str | None = None) -> bool:
    """Return whether ``failure`` can inject usefully on coverage ``column``."""
    cls = get_failure_class(failure)
    if cls is None:
        raise ValueError(f"Unknown failure {failure!r}")
    return cls.is_compatible(column, device_profile)


def compatible_columns(failure: str) -> list[str]:
    """Return coverage columns compatible with ``failure``."""
    from nika.net_env.net_env_pool import coverage_columns

    return [col for col in coverage_columns() if compatible(failure, col)]


def create_failure(
    failure_names: list,
    scenario_name: str,
    **kwargs,
) -> Failure:
    """Get a failure instance for the given root cause name(s)."""
    if not isinstance(failure_names, list) or len(failure_names) == 0:
        raise ValueError("failure_names must be a list of failure IDs.")

    classes = []
    for name in failure_names:
        cls = get_failure_class(name)
        if cls is None:
            raise KeyError(name)
        classes.append(cls)

    if len(classes) > 1:
        sub_faults = [cls(scenario_name=scenario_name, **kwargs) for cls in classes]
        return MultiFault(
            sub_faults=sub_faults,
            failure_names=failure_names,
            scenario_name=scenario_name,
            **kwargs,
        )

    return classes[0](scenario_name=scenario_name, **kwargs)
