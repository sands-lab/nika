"""JSON request/response shapes for the NIKA Remote HTTP API."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from nika.engine_protocol import AgentAccess
from nika.net_env.deploy_options import DeployOptions

REMOTE_API_VERSION = 1
SUPPORTED_REMOTE_API_VERSIONS: frozenset[int] = frozenset({REMOTE_API_VERSION})

PolicyMode = Literal["two_phase"]

# Append-only session logs the agent host follows while a remote trial runs.
FOLLOWED_LOGS = ("nika.jsonl", "messages.jsonl")


class _RemoteRequest(BaseModel):
    """Reject unknown request fields so the daemon refuses unsupported options."""

    model_config = ConfigDict(extra="forbid")


class HealthResponse(BaseModel):
    status: str = "ok"
    role: str = "nika-remote"
    api_version: int = REMOTE_API_VERSION
    # Host versions may be unavailable when the runtime is offline.
    docker: str | None = None
    kernel: str | None = None


class EnvStartRequest(DeployOptions):
    scenario: str
    topo_size: str | None = None
    redeploy: bool = True
    instance_tag: str | None = None
    session_tag: str | None = None
    session_id: str | None = None
    # Names this deployment, so the caller can close it if the reply is lost.
    agent_session_id: str | None = None
    result_dir: str | Path | None = None
    static_validation: bool = False
    telemetry: list[str] = Field(default_factory=list)
    traffic: dict[str, Any] | None = None
    defer_background_traffic: bool = False
    defer_business_traffic: bool = False

    @field_validator("result_dir", mode="before")
    @classmethod
    def _coerce_path(cls, value: Any) -> Any:
        if isinstance(value, os.PathLike):
            return os.fspath(value)
        return value

    def deploy_options(self) -> DeployOptions:
        """Extract the scenario-level deployment options."""
        return DeployOptions(**super().to_start_kwargs())

    def to_start_kwargs(self, *, agent_session_id: str | None = None) -> dict[str, Any]:
        """Return keyword arguments for :func:`nika.execution.env_start.start_net_env`."""
        return {
            "redeploy": self.redeploy,
            "instance_tag": self.instance_tag,
            "session_tag": self.session_tag,
            "result_dir": self.result_dir,
            "session_id": self.session_id,
            **super().to_start_kwargs(),
            "static_validation": self.static_validation,
            "telemetry": self.telemetry,
            "traffic": self.traffic,
            "defer_background_traffic": self.defer_background_traffic,
            "defer_business_traffic": self.defer_business_traffic,
            "agent_session_id": (
                agent_session_id
                if agent_session_id is not None
                else self.agent_session_id
            ),
        }


class SchedulePrepareRequest(_RemoteRequest):
    schedule: dict[str, Any]
    traffic: dict[str, Any] | None = None
    benchmark_version: str | None = None
    expected_root_causes: list[dict[str, Any]] | None = None
    restored: bool = False


class EnvStartResponse(BaseModel):
    session_id: str
    session: dict[str, Any] = Field(default_factory=dict)


class FailureInjectRequest(_RemoteRequest):
    session_id: str
    failure_names: list[str]
    param_overrides: dict[str, Any] = Field(default_factory=dict)
    # Benchmark root causes the injected ground truth must match.
    expected_root_causes: list[dict[str, Any]] | None = None


class FailureInjectResponse(BaseModel):
    session_id: str
    session: dict[str, Any] = Field(default_factory=dict)


class McpAttachRequest(_RemoteRequest):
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


class SessionCloseRequest(_RemoteRequest):
    agent_session_id: str | None = None
    undeploy: bool = True
    stop_all: bool = False


class SessionRebindRequest(_RemoteRequest):
    """Give a running session a fresh identity (e.g. after a VM snapshot restore)."""

    session_id: str
    # Minted by the agent host: a restored lab host's clock is the snapshot's.
    agent_session_id: str | None = None
    # Healthy image restores resume transient protocols before failure injection.
    restore_runtime: bool = False


class SessionRebindResponse(BaseModel):
    session_id: str
    session: dict[str, Any] = Field(default_factory=dict)


class SessionVerifyRequest(_RemoteRequest):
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


class EngineStartRequest(_RemoteRequest):
    """Start a release's benchmark engine container on the lab host."""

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
