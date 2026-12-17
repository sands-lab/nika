"""Agent type registry used by ``nika agent run``.

Every agent is described by one :class:`AgentSpec`. Built-in agents are listed
in :data:`BUILTIN_AGENTS`; one-file agents under ``src/agent/custom`` by
:mod:`nika.agents.custom`; agents developed outside NIKA by
:mod:`nika.agents.plugins` (``nika agent add`` or a ``module:Class`` import path).
"""

from __future__ import annotations

import asyncio
import importlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from agent.runtime.task import instantiate_agent
from nika.agents import builtin_metadata
from nika.agents.pipeline import (
    AgentPipeline,
    ReportMapperProtocol,
    run_with_timeout,
)
from nika.run_config.providers import (
    BUILTIN_AGENT_METADATA,
)

if TYPE_CHECKING:
    import agent as agent_pkg
    from nika.execution.schedule import SessionScheduler
    from nika.remote.schedule import RemoteSessionScheduler


Provider = builtin_metadata.Provider
ALL_PROVIDERS = builtin_metadata.ALL_PROVIDERS


@dataclass(frozen=True)
class AgentSpec(builtin_metadata.AgentMetadata):
    """Agent settings with execution-side client and class resolution."""

    def client_family(self, provider: str | None) -> Literal["openai", "anthropic"]:
        """Model client family that receives *provider*'s credentials."""
        if provider in ("openai", "anthropic"):
            return provider
        return self.credential_family

    def load_class(self) -> type[agent_pkg.DiagnosisAgent]:
        """Import the agent class in this process (host-run agents only)."""
        module_name, _, attr = self.class_path.partition(":")
        try:
            module = importlib.import_module(module_name)
            cls = getattr(module, attr)
        except (ImportError, AttributeError) as exc:
            raise ValueError(
                f"Cannot load agent {self.id!r} from {self.class_path!r}: {exc}."
            ) from exc
        # The host does not import the agent base class, so check its interface.
        if not all(
            callable(getattr(cls, name, None))
            for name in ("run_diagnosis", "run_submission")
        ):
            raise ValueError(
                f"Agent {self.id!r}: {self.class_path!r} is not a DiagnosisAgent class."
            )
        return cls


BUILTIN_AGENTS = tuple(AgentSpec(**row) for row in BUILTIN_AGENT_METADATA)

_BUILTINS_BY_ID = {spec.id: spec for spec in BUILTIN_AGENTS}


def find_agent_spec(agent_type: str) -> AgentSpec | None:
    """Return the spec for *agent_type*, or ``None`` when it is unknown.

    Built-in IDs win, then ``custom.<name>`` files, then agents registered
    with ``nika agent add``, then ``module:Class`` import paths.
    """
    name = agent_type.strip()
    if spec := _BUILTINS_BY_ID.get(name.lower()):
        return spec
    from nika.agents.custom import find_custom_agent_spec
    from nika.agents.plugins import find_external_agent_spec

    if spec := find_custom_agent_spec(name):
        return spec

    return find_external_agent_spec(name)


def get_agent_spec(agent_type: str) -> AgentSpec:
    if spec := find_agent_spec(agent_type):
        return spec
    raise ValueError(f"Unsupported agent type: {agent_type!r}")


class _NativePipeline(AgentPipeline):
    def __init__(self, agent: agent_pkg.DiagnosisAgent, task_description: str):
        self.agent = agent
        self.description = self.prompt = task_description

    async def diagnose(self) -> tuple[str, bool]:
        return await self.agent.run_diagnosis(self.prompt), False

    def resume(self, report: str) -> None:
        from nika.execution.schedule import continuation_prompt

        self.prompt = continuation_prompt(self.description, report)

    async def wait(
        self, scheduler: SessionScheduler | RemoteSessionScheduler, revision: int
    ) -> None:
        await asyncio.to_thread(scheduler.wait_for_progress, revision, 1.0)

    async def submit(self, report: str, context: dict) -> None:
        await self.agent.run_submission(report, context)

    async def map_report(
        self, mapper: ReportMapperProtocol, report: str, context: dict
    ) -> None:
        await mapper.run(
            report,
            context,
            session_id=self.agent.session_id,
            scenario_name=self.agent.scenario_name,
            trace_dir=self.agent.trace_dir,
            stream_output=self.agent.stream_output,
        )


def run_agent(
    agent: agent_pkg.DiagnosisAgent,
    task_description: str,
    *,
    timeout_sec: int,
    host_session_id: str | None = None,
    report_mapper: ReportMapperProtocol | None = None,
) -> None:
    """Run all native phases under one budget, disabled when timeout_sec <= 0."""
    pipeline = _NativePipeline(agent, task_description).run(
        host_session_id or agent.session_id, agent.session_id, report_mapper
    )
    asyncio.run(
        run_with_timeout(pipeline, timeout_sec, timeout_sec)
        if timeout_sec > 0
        else pipeline
    )


def create_agent(
    agent_type: str,
    *,
    session_id: str,
    model: str,
    llm_provider: str | None = None,
    max_steps: int = 20,
    reasoning_effort: str | None = None,
    max_tokens: int | None = None,
    stream_output: bool = True,
) -> agent_pkg.DiagnosisAgent:
    """Instantiate a host-run agent (``template=None``) in this process."""
    spec = get_agent_spec(agent_type)
    if spec.template is not None:
        raise RuntimeError(f"Agent {agent_type!r} runs only inside its sandbox")
    if spec.requires_provider and not llm_provider:
        raise ValueError(
            f"{agent_type} requires an LLM provider: set agent.provider in "
            "config/nika.yaml or pass -p/--provider."
        )

    return instantiate_agent(
        spec.load_class(),
        session_id=session_id,
        model=model,
        llm_provider=llm_provider,
        max_steps=max_steps,
        reasoning_effort=reasoning_effort,
        max_tokens=max_tokens,
        stream_output=stream_output,
    )
