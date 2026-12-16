"""JSON request/response shapes for the NIKA Remote HTTP API."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from nika.engine_protocol import AgentAccess

PolicyMode = Literal["two_phase"]

# Append-only session logs the agent host follows while a remote trial runs.
FOLLOWED_LOGS = ("nika.jsonl", "messages.jsonl")


class HealthResponse(BaseModel):
    status: str = "ok"
    role: str = "nika-remote"
    # Host versions may be unavailable when the runtime is offline.
    docker: str | None = None
    kernel: str | None = None


class EnvStartRequest(BaseModel):
    scenario: str
    topo_size: str | None = None
    redeploy: bool = True
    instance_tag: str | None = None
    session_tag: str | None = None
    session_id: str | None = None
    # Names this deployment, so the caller can close it if the reply is lost.
    agent_session_id: str | None = None
    result_dir: str | None = None
    topo: str | None = None
    igp: str | None = None
    metric_strategy: str | None = None
    constant_metric: int | None = None
    bgp_mode: str | None = None
    rpki: bool | None = None
    backend: str | None = None
    device_profile: str | None = None
    static_validation: bool = False
    telemetry: list[str] = Field(default_factory=list)
    traffic: dict[str, Any] | None = None
    defer_background_traffic: bool = False
    defer_business_traffic: bool = False


class SchedulePrepareRequest(BaseModel):
    schedule: dict[str, Any]
    traffic: dict[str, Any] | None = None
    benchmark_version: str | None = None
    expected_root_causes: list[dict[str, Any]] | None = None
    restored: bool = False


class EnvStartResponse(BaseModel):
    session_id: str
    session: dict[str, Any] = Field(default_factory=dict)


class FailureInjectRequest(BaseModel):
    session_id: str
    failure_names: list[str]
    param_overrides: dict[str, Any] = Field(default_factory=dict)
    # Benchmark root causes the injected ground truth must match.
    expected_root_causes: list[dict[str, Any]] | None = None


class FailureInjectResponse(BaseModel):
    session_id: str
    session: dict[str, Any] = Field(default_factory=dict)


class McpAttachRequest(BaseModel):
    tool_call_limits: (
        dict[Literal["diagnosis", "submission"], Annotated[int, Field(ge=0)]] | None
    ) = None
    policy_mode: PolicyMode = "two_phase"
    public_host: str | None = None
    # The access policy the gateway enforces; ``None``: the server's run config.
    access: AgentAccess | None = None


class McpAttachResponse(BaseModel):
    session_id: str
    gateway_port: int
    gateway_base_url: str
    # Host-only secret for POST /gateway/sessions/{id}/phase.
    phase_token: str = ""
    # Secret every MCP request of the session carries (X-Session-Token).
    session_token: str = ""


class SessionCloseRequest(BaseModel):
    agent_session_id: str | None = None
    undeploy: bool = True
    stop_all: bool = False


class SessionRebindRequest(BaseModel):
    """Give a running session a fresh identity (e.g. after a VM snapshot restore)."""

    session_id: str
    # Minted by the agent host: a restored lab host's clock is the snapshot's.
    agent_session_id: str | None = None
    # Healthy image restores resume transient protocols before failure injection.
    restore_runtime: bool = False


class SessionRebindResponse(BaseModel):
    session_id: str
    session: dict[str, Any] = Field(default_factory=dict)


class SessionVerifyRequest(BaseModel):
    """Verify a session and optionally establish its initial healthy baseline."""

    initial_baseline: bool = False


class SessionLogResponse(BaseModel):
    """Complete lines appended to a session log since ``offset``."""

    data: str
    offset: int
    # Daemon wall clock when the chunk was read; lets the client record its offset.
    server_time: float


class SessionContainersResponse(BaseModel):
    session_id: str
    lab_name: str
    containers: list[dict[str, Any]] = Field(default_factory=list)


class EngineStartRequest(BaseModel):
    """Start a release's benchmark engine container on the lab host."""

    model_config = ConfigDict(extra="forbid")

    release: str
    # The manifest's ``engine`` block (``tag``, ``image``), or the ``image`` a
    # run recorded.
    engine: dict[str, Any]
    # Absolute results folder of the run on the agent host. The engine sees a
    # lab-host folder at this path, so trial paths need no translation.
    results_root: str
    # Lab images the release requires (``images.required``).
    images: list[str] = Field(default_factory=list)


class EngineStartResponse(BaseModel):
    engine_id: str
    # The engine's own token; the daemon forwards it with each lifecycle call.
    token: str
    image_id: str
    # The daemon aborts the engine's trials and stops it this long after the
    # agent host's last request.
    lease_sec: float


class ErrorBody(BaseModel):
    error: str
    error_type: str | None = None
