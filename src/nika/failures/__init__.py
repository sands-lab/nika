"""Public failure definitions, verification and resource selection."""

from nika.failures.base import (
    CustomProbes,
    Failure,
    FailureDomain,
    HostFailure,
    build_verify_result,
)
from nika.failures.rca.inventory import interface_on

__all__ = [
    "CustomProbes",
    "Failure",
    "FailureDomain",
    "HostFailure",
    "build_verify_result",
    "interface_on",
]
