"""Public failure definitions, verification and resource selection."""

from nika.failures.base import (
    CustomProbes,
    Failure,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.rca.inventory import interface_on
from nika.net_env.routing_checks import register_routing_failure_check_resolver


def _resolve_routing_validation_handler(failure_id: str):
    from nika.failures.registry import get_failure_class

    cls = get_failure_class(failure_id)
    return cls.routing_validation_handler() if cls is not None else None


def ensure_routing_failure_check_resolver_registered() -> None:
    """Register the failure-layer routing validation check resolver."""
    register_routing_failure_check_resolver(_resolve_routing_validation_handler)


ensure_routing_failure_check_resolver_registered()

__all__ = [
    "CustomProbes",
    "Failure",
    "FailureDomain",
    "HostFailure",
    "build_verify_result",
    "ensure_routing_failure_check_resolver_registered",
    "interface_on",
]
