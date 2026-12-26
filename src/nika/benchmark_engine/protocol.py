"""Public re-export of :mod:`nika.engine_protocol`.

Kept at ``nika.benchmark_engine.protocol`` for public contract stability.
Internal packages below :mod:`nika.benchmark_engine` import from
:mod:`nika.engine_protocol` directly so pure wire types do not pull the
engine package into dependency cycles.
"""

from __future__ import annotations

from nika.engine_protocol import (
    API_VERSION as API_VERSION,
)
from nika.engine_protocol import (
    API_VERSIONS as API_VERSIONS,
)
from nika.engine_protocol import (
    ATTEMPT_FENCED_HEADER as ATTEMPT_FENCED_HEADER,
)
from nika.engine_protocol import (
    ENGINE_TOKEN_HEADER as ENGINE_TOKEN_HEADER,
)
from nika.engine_protocol import (
    RESERVED_METRIC_KEYS as RESERVED_METRIC_KEYS,
)
from nika.engine_protocol import (
    SCORE_STATUSES as SCORE_STATUSES,
)
from nika.engine_protocol import (
    SUMMARY_METADATA_COLUMNS as SUMMARY_METADATA_COLUMNS,
)
from nika.engine_protocol import (
    SUPPORTED_API_VERSIONS as SUPPORTED_API_VERSIONS,
)
from nika.engine_protocol import (
    TRACE_KEYS as TRACE_KEYS,
)
from nika.engine_protocol import (
    AccessPolicy as AccessPolicy,
)
from nika.engine_protocol import (
    AgentAccess as AgentAccess,
)
from nika.engine_protocol import (
    AgentEndpoints as AgentEndpoints,
)
from nika.engine_protocol import (
    AgentTask as AgentTask,
)
from nika.engine_protocol import (
    EngineCapabilities as EngineCapabilities,
)
from nika.engine_protocol import (
    EngineDescription as EngineDescription,
)
from nika.engine_protocol import (
    EngineError as EngineError,
)
from nika.engine_protocol import (
    FailureOutcome as FailureOutcome,
)
from nika.engine_protocol import (
    FaultCheck as FaultCheck,
)
from nika.engine_protocol import (
    GatewayRequest as GatewayRequest,
)
from nika.engine_protocol import (
    HostInfo as HostInfo,
)
from nika.engine_protocol import (
    LifecycleProtocol as LifecycleProtocol,
)
from nika.engine_protocol import (
    Resource as Resource,
)
from nika.engine_protocol import (
    ResourceClass as ResourceClass,
)
from nika.engine_protocol import (
    ScheduleOperation as ScheduleOperation,
)
from nika.engine_protocol import (
    Scores as Scores,
)
from nika.engine_protocol import (
    ScoreStatus as ScoreStatus,
)
from nika.engine_protocol import (
    ScoreValue as ScoreValue,
)
from nika.engine_protocol import (
    TaskInfo as TaskInfo,
)
from nika.engine_protocol import (
    TaskList as TaskList,
)
from nika.engine_protocol import (
    TrialHandle as TrialHandle,
)
from nika.engine_protocol import (
    TrialRequest as TrialRequest,
)
from nika.engine_protocol import (
    TrialState as TrialState,
)
from nika.engine_protocol import (
    TrialStatus as TrialStatus,
)
from nika.engine_protocol import (
    TrialStopStatus as TrialStopStatus,
)
from nika.engine_protocol import (
    UnsupportedContractVersion as UnsupportedContractVersion,
)
from nika.engine_protocol import (
    __all__ as __all__,
)
from nika.engine_protocol import (
    extract_trial_metrics as extract_trial_metrics,
)
from nika.engine_protocol import (
    negotiate_api_version as negotiate_api_version,
)
from nika.engine_protocol import (
    require_supported as require_supported,
)
