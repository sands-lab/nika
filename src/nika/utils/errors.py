"""Root NIKA exception hierarchy and shared domain error families."""

from __future__ import annotations

from typing import ClassVar

__all__ = [
    "AgentTimeoutError",
    "NikaConfigError",
    "NikaContractError",
    "NikaEngineError",
    "NikaError",
    "NikaFailureError",
    "NikaLeaderboardError",
    "NikaReleaseError",
    "NikaRemoteError",
    "NikaRuntimeError",
    "NikaScenarioError",
    "NikaValidationError",
    "RuntimeCapabilityError",
    "http_status_for",
]


class NikaError(Exception):
    """Base class for all NIKA domain exceptions."""

    http_status: ClassVar[int | None] = None


class NikaConfigError(NikaError):
    """Configuration loading, resolution, or schema error."""


class NikaContractError(NikaError):
    """Protocol, wire-schema, or contract version error."""


class NikaScenarioError(NikaError):
    """Network scenario authoring, synthesis, or verification error."""


class NikaFailureError(NikaError):
    """Fault authoring, targeting, injection, or root-cause error."""


class NikaRuntimeError(NikaError):
    """Lab runtime, scheduler, container, or host execution error."""


class RuntimeCapabilityError(NikaRuntimeError, RuntimeError):
    """Raised when a runtime backend or platform cannot provide a requested operation."""


class NikaValidationError(NikaError):
    """Static or behavioral network validation error."""


class NikaEngineError(NikaError):
    """Benchmark engine lifecycle, isolation, or container error."""


class NikaRemoteError(NikaError):
    """NIKA Remote daemon or HTTP client error."""


class NikaReleaseError(NikaError):
    """Benchmark release catalog, manifest, or freezing error."""


class NikaLeaderboardError(NikaError):
    """Leaderboard submission packing, validation, or publishing error."""


class AgentTimeoutError(NikaError, RuntimeError):
    """The agent run exceeded ``agent.timeout_sec``."""


def http_status_for(exc: BaseException) -> int:
    """Map NIKA domain and request-parsing exceptions to HTTP status codes.

    Client and domain-input errors map to 4xx (400/404/409). Internal
    programming errors such as bare ``KeyError`` or ``TypeError`` map to
    500 so servers log them as bugs instead of masking them as bad requests.
    """
    if isinstance(exc, NikaError) and exc.http_status is not None:
        return exc.http_status
    if isinstance(exc, FileNotFoundError):
        return 404
    if isinstance(exc, (FileExistsError, BlockingIOError)):
        return 409
    if isinstance(
        exc,
        (
            ValueError,  # covers json.JSONDecodeError and pydantic.ValidationError
            NikaConfigError,
            NikaContractError,
            NikaValidationError,
            NikaScenarioError,
            NikaFailureError,
        ),
    ):
        return 400
    return 500
