"""The task an agent runs, as written by the host into ``task.json``."""

from __future__ import annotations

import inspect
import json
import math
import os
from dataclasses import asdict, dataclass, field, fields
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict, get_args, get_type_hints

from agent.runtime.contract import (
    CONTRACT_VERSION,
    ENV_WORKSPACE,
    TASK_FILENAME,
    is_text_map,
)

if TYPE_CHECKING:
    from typing import Unpack


class AgentSettings(TypedDict):
    """Run settings available to a harness constructor in either runtime."""

    session_id: str
    model: str | None
    llm_provider: str | None
    max_steps: int
    reasoning_effort: str | None
    max_tokens: int | None
    stream_output: bool


def instantiate_agent[AgentT](
    agent_class: type[AgentT], **settings: Unpack[AgentSettings]
) -> AgentT:
    """Give the constructor only the run settings it declares."""
    remaining = dict(settings)
    args = []
    kwargs = {}
    for name, param in inspect.signature(agent_class).parameters.items():
        if param.kind is inspect.Parameter.POSITIONAL_ONLY:
            value = remaining.pop(name, param.default)
            if value is inspect.Parameter.empty:
                raise TypeError(f"Missing required positional argument {name!r}")
            args.append(value)
        elif param.kind is inspect.Parameter.VAR_KEYWORD:
            kwargs = remaining
        elif param.kind is not inspect.Parameter.VAR_POSITIONAL and name in remaining:
            kwargs[name] = remaining[name]
    return agent_class(*args, **kwargs)


@dataclass(frozen=True)
class LlmClientSettings:
    """Timeout, retries, streaming and sampling of the agent's model client."""

    timeout_sec: float = 480.0
    max_retries: int = 2
    stream: bool = True
    # Sampling. None = not sent, so the server applies the model's defaults.
    temperature: float | None = None
    top_p: float | None = None
    seed: int | None = None

    def sampling(self, *, seed: bool = True) -> dict[str, float | int]:
        """The sampling parameters that are set; *seed* ``False`` drops the seed."""
        params = {"temperature": self.temperature, "top_p": self.top_p}
        if seed:
            params["seed"] = self.seed
        return {key: value for key, value in params.items() if value is not None}


class McpServer(TypedDict):
    """An HTTP client entry in task.json."""

    transport: Literal["http"]
    url: str
    headers: dict[str, str]


def _validate_scalars(model: type, values: dict[str, Any], prefix: str = "") -> None:
    """Apply the same scalar types used to generate the workspace schema."""
    for name, annotation in get_type_hints(model).items():
        if name not in values or name in ("llm", "mcp_servers"):
            continue
        value = values[name]
        allowed = get_args(annotation) or (annotation,)
        # JSON numbers exclude booleans and include integers written as 1.0.
        if int in allowed and isinstance(value, float) and value.is_integer():
            values[name] = int(value)
        elif type(value) is int and float in allowed:
            continue
        elif type(value) not in allowed or (
            isinstance(value, float) and not math.isfinite(value)
        ):
            raise TypeError(f"Invalid {prefix}{name} in {TASK_FILENAME}")


@dataclass(frozen=True)
class Task:
    """Everything an agent needs to run one phase.

    ``mcp_servers`` maps each MCP server of the session to its HTTP client
    entry (``transport``, ``url``, ``headers``); the gateway, not this list,
    decides which servers a phase may call.
    """

    session_id: str
    agent_class: str
    task_description: str
    mcp_servers: dict[str, McpServer]
    model: str | None = None
    llm_provider: str | None = None
    max_steps: int = 20
    reasoning_effort: str | None = None
    max_tokens: int | None = None
    stream_output: bool = True
    scenario_name: str = ""
    llm: LlmClientSettings = field(default_factory=LlmClientSettings)
    # 0 disables the MCP read timeout.
    mcp_read_timeout_sec: float = 120.0
    enable_skills: bool = False
    contract_version: int = CONTRACT_VERSION

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Task:
        if not isinstance(data, dict):
            raise TypeError(f"Expected an object in {TASK_FILENAME}")
        values = {f.name: data[f.name] for f in fields(cls) if f.name in data}
        _validate_scalars(cls, values)
        if "llm" in values:
            if not isinstance(values["llm"], dict):
                raise TypeError(f"Expected an llm object in {TASK_FILENAME}")
            llm = values["llm"].copy()
            _validate_scalars(LlmClientSettings, llm, "llm.")
            values["llm"] = LlmClientSettings(**llm)
        task = cls(**values)
        if not isinstance(task.mcp_servers, dict):
            raise TypeError(f"Expected an mcp_servers object in {TASK_FILENAME}")
        for name, server in task.mcp_servers.items():
            if (
                not isinstance(server, dict)
                or server.get("transport") != "http"
                or not isinstance(server.get("url"), str)
                or not is_text_map(server.get("headers"))
            ):
                raise TypeError(f"Invalid MCP server entry {name!r} in {TASK_FILENAME}")
        return task


def workspace_dir() -> Path:
    """The agent workspace: ``$AGENT_WORKSPACE``, else the working directory."""
    return Path(os.environ.get(ENV_WORKSPACE, "").strip() or os.getcwd()).resolve()


def read_workspace_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in {path.name}: {exc}") from exc


@lru_cache(maxsize=1)
def _load(path: Path) -> Task:
    return Task.from_dict(read_workspace_json(path))


def current_task() -> Task:
    """The task of this sandbox, read once from ``task.json``."""
    path = workspace_dir() / TASK_FILENAME
    if not path.is_file():
        raise RuntimeError(f"No {TASK_FILENAME} in the agent workspace {path.parent}")
    return _load(path)
