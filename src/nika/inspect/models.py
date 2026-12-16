"""Pydantic models for the session inspect viewer."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from nika.utils.session_artifacts import FAILURE_NAMES_KEY

EventSource = Literal["agent", "nika"]
EventKind = Literal[
    "lifecycle",
    "llm",
    "tool_call",
    "tool_result",
    "tool_error",
    "phase",
    "score",
    "submission",
    "system",
    "other",
]


class ToolPayload(BaseModel):
    name: str | None = None
    input: Any = None
    output: Any = None
    tool_call_id: str | None = None
    error: str | None = None


class CanonicalTraceEvent(BaseModel):
    """Normalized event for the merged agent + NIKA timeline."""

    id: str
    timestamp: str | None = None
    source: EventSource
    kind: EventKind
    title: str
    summary: str = ""
    phase: str | None = None
    event: str | None = None
    tool: ToolPayload | None = None
    duration_ms: float | None = None
    # Start of the operation that ends at ``timestamp`` (e.g. one LLM block).
    start_timestamp: str | None = None
    raw: dict[str, Any] = Field(default_factory=dict)
    # ``raw`` had long strings/lists cut; fetch the full event on demand.
    truncated: bool = False


class RcaMatch(BaseModel):
    """Submitted vs ground-truth ``(resource, fault_type)`` pairs, as RCA F1 matches them."""

    found: int
    expected: int
    wrong: int


class ArtifactFlags(BaseModel):
    run: bool = False
    messages: bool = False
    nika: bool = False
    ground_truth: bool = False
    submission: bool = False
    eval_metrics: bool = False
    llm_judge: bool = False
    annotations: bool = False


class Annotations(BaseModel):
    """Human review notes kept beside the session artifacts (``annotations.json``)."""

    tags: list[str] = Field(default_factory=list)

    @field_validator("tags")
    @classmethod
    def _clean_tags(cls, tags: list[str]) -> list[str]:
        return list(dict.fromkeys(t.strip() for t in tags if t.strip()))


class SessionSummary(BaseModel):
    session_id: str
    # Stable unique id for API routing when the same trial id appears in
    # multiple benchmark runs (relative path under the results root).
    session_key: str | None = None
    session_dir: str
    status: Literal["running", "finished", "aborted", "error"]
    # Pipeline stage of a running session (``deploy``, ``agent: diagnosis``, …).
    stage: str | None = None
    lab_name: str | None = None
    # Lab runtime backend: ``kathara`` | ``containerlab`` (from run.json).
    backend: str | None = None
    scenario_name: str | None = None
    scenario_topo_size: str | None = None
    agent_type: str | None = None
    model: str | None = None
    llm_provider: str | None = None
    model_config = ConfigDict(serialize_by_alias=True, allow_inf_nan=False)
    failure_names: list[str] = Field(
        default_factory=list, serialization_alias=FAILURE_NAMES_KEY
    )
    failure_domain: str | None = None
    # Inject / localization params from the trial fingerprint (host_name, intf, …).
    inject_params: dict[str, str] = Field(default_factory=dict)
    start_time: str | None = None
    end_time: str | None = None
    outcome: str | None = None
    detection_score: float | None = None
    rca_f1: float | None = None
    rca_match: RcaMatch | None = None
    localization_f1: float | None = None
    in_tokens: int | None = None
    out_tokens: int | None = None
    steps: int | None = None
    tool_calls: int | None = None
    tags: list[str] = Field(default_factory=list)
    artifacts: ArtifactFlags = Field(default_factory=ArtifactFlags)
    # Present when this session is a benchmark trial (or stamped from a job).
    is_benchmark: bool = False
    case_key: str | None = None
    trial_id: str | None = None
    trial_index: int | None = None
    benchmark_id: str | None = None
    benchmark_version: str | None = None
    benchmark_split: str | None = None
    benchmark_run_id: str | None = None
    benchmark_official: bool | None = None
    benchmark_n_trials: int | None = None
    scoring_id: str | None = None
    benchmark_label: str | None = None


class BenchmarkRunSummary(BaseModel):
    """Aggregated view of sessions that share one benchmark run."""

    run_key: str
    label: str
    benchmark_id: str | None = None
    benchmark_version: str | None = None
    benchmark_split: str | None = None
    benchmark_run_id: str | None = None
    benchmark_official: bool | None = None
    agent_type: str | None = None
    model: str | None = None
    scoring_id: str | None = None
    expected_trials: int | None = None
    session_count: int = 0
    finished_count: int = 0
    mean_rca_f1: float | None = None


class BenchmarkProgressDoc(BaseModel):
    """Live suite progress from ``runtime/benchmark_runs/{run_id}.json``."""

    run_id: str
    result_dir: str
    status: str
    total_trials: int = 0
    completed_trials: int = 0
    pending_trials: int = 0
    updated_at: str | None = None
    benchmark_id: str | None = None
    version: str | None = None
    agent_type: str | None = None
    model: str | None = None


class BenchmarkProgressResponse(BaseModel):
    runs: list[BenchmarkProgressDoc] = Field(default_factory=list)
    total: int = 0


class LlmRequestStats(BaseModel):
    """Completed LLM request wall times of one session (see ``llm_request_durations``)."""

    n: int = 0
    sum_ms: float = 0.0
    min_ms: float | None = None
    max_ms: float | None = None


class LlmStatsResponse(BaseModel):
    """Per-session LLM request stats, keyed by the requested session id."""

    stats: dict[str, LlmRequestStats] = Field(default_factory=dict)


class ScheduleOccurrence(BaseModel):
    event_index: int
    occurrence_index: int
    occurrence_count: int
    label: str
    kind: Literal["failure", "traffic"] = "failure"
    state: str = "pending"
    planned_start: float
    planned_stop: float | None = None
    actual_start: float | None = None
    verified_at: float | None = None
    actual_stop: float | None = None


class ScheduleProgress(BaseModel):
    state: str
    started_at: str | None = None
    elapsed_sec: float = 0
    completed_operations: int
    total_operations: int
    active_occurrences: int
    agent_start: float | None = None
    agent_actual_start: float | None = None
    next_label: str | None = None
    next_at: float | None = None
    error: str | None = None
    occurrences: list[ScheduleOccurrence] = Field(default_factory=list)


class SessionDetail(SessionSummary):
    run: dict[str, Any] = Field(default_factory=dict)
    task_description: str | None = None
    schedule: ScheduleProgress | None = None


class SessionFacets(BaseModel):
    """Distinct filter values present in the results root."""

    statuses: list[str] = Field(default_factory=list)
    scenarios: list[str] = Field(default_factory=list)
    agents: list[str] = Field(default_factory=list)
    models: list[str] = Field(default_factory=list)
    model_config = ConfigDict(serialize_by_alias=True)
    failures: list[str] = Field(default_factory=list, serialization_alias="problems")
    failure_domains: list[str] = Field(default_factory=list)
    topo_sizes: list[str] = Field(default_factory=list)
    trial_indices: list[int] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)


class SessionListResponse(BaseModel):
    sessions: list[SessionSummary]
    benchmarks: list[BenchmarkRunSummary] = Field(default_factory=list)
    facets: SessionFacets = Field(default_factory=SessionFacets)
    results_root: str
    selected_root: str = "."
    total: int


class ResultsRootOption(BaseModel):
    id: str
    label: str
    path: str


class ResultsRootsResponse(BaseModel):
    base_root: str
    selected_root: str = "."
    results_root: str
    roots: list[ResultsRootOption] = Field(default_factory=list)


class BrowseEntry(BaseModel):
    name: str
    path: str
    has_sessions: bool = False


class BrowseResponse(BaseModel):
    path: str
    parent: str | None = None
    base_root: str
    entries: list[BrowseEntry] = Field(default_factory=list)


class TimelineResponse(BaseModel):
    session_id: str
    events: list[CanonicalTraceEvent]
    total: int


class ContentSearchResponse(BaseModel):
    session_id: str
    query: str
    event_ids: list[str] = Field(default_factory=list)


class RawArtifact(BaseModel):
    """One file the Raw tab can open."""

    name: str
    size: int


class RawArtifactData(BaseModel):
    filename: str
    data: Any = None
    size: int
    # Only the first ``RAW_MAX_BYTES`` were read.
    truncated: bool = False


class ScoresResponse(BaseModel):
    session_id: str
    eval_metrics: dict[str, Any] | None = None
    ground_truth: dict[str, Any] | None = None
    submission: dict[str, Any] | None = None
    llm_judge: dict[str, Any] | None = None
