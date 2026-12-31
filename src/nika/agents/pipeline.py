"""Host orchestration shared by native and sandbox agent runs."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Awaitable
from typing import TYPE_CHECKING, Any, Protocol

from nika.utils.errors import AgentTimeoutError

if TYPE_CHECKING:
    from nika.execution.schedule import SessionScheduler
    from nika.remote.schedule import RemoteSessionScheduler


class ReportMapperProtocol(Protocol):
    async def run(
        self,
        diagnosis_report: str,
        context: dict[str, Any],
        *,
        session_id: str,
        scenario_name: str,
        trace_dir: str,
        stream_output: bool,
    ) -> str: ...


async def run_with_timeout(
    operation: Awaitable[object], timeout_sec: float | None, budget_sec: int
) -> None:
    """Classify only expiry of the run budget as an agent timeout."""
    budget = asyncio.timeout(timeout_sec)
    try:
        async with budget:
            await operation
    except TimeoutError:
        if not budget.expired():
            raise
    else:
        return
    # A chained TimeoutError would be classified as an LLM endpoint timeout.
    raise AgentTimeoutError(f"agent run exceeded agent.timeout_sec ({budget_sec}s)")


class AgentPipeline(ABC):
    """Run each diagnosis to completion before deciding whether to freeze it."""

    @abstractmethod
    async def diagnose(self) -> tuple[str, bool]:
        """Return the report and whether the host stopped the worker at its budget."""

    @abstractmethod
    def resume(self, report: str) -> None:
        """Prepare the next prompt before sampling the observation revision."""

    @abstractmethod
    async def wait(
        self, scheduler: SessionScheduler | RemoteSessionScheduler, revision: int
    ) -> None:
        """Wait for schedule progress within the execution budget."""

    def prepare_submission(self) -> None:
        """Switch phase-specific recording before advancing the gateway."""

    @abstractmethod
    async def submit(self, report: str, context: dict) -> None:
        """Run the harness's structured submission worker."""

    @abstractmethod
    async def map_report(
        self, mapper: ReportMapperProtocol, report: str, context: dict
    ) -> None:
        """Run the host mapper within the remaining execution budget."""

    async def run(
        self,
        host_session_id: str,
        agent_session_id: str,
        mapper: ReportMapperProtocol | None,
    ) -> None:
        from nika.agents.mcp_config import begin_submission_mcp_phase
        from nika.execution.schedule import scheduler_for

        scheduler = scheduler_for(host_session_id)
        while True:
            # Even if the timeline finishes during diagnosis, the agent must
            # observe the completed network at least once.
            observed_complete = scheduler.complete.is_set() if scheduler else True
            revision = scheduler.observation_revision() if scheduler else 0
            report, exhausted = await self.diagnose()
            if scheduler is None:
                break
            scheduler.raise_if_failed()
            if observed_complete:
                break
            if exhausted:
                raise RuntimeError(
                    "Diagnosis request budget exhausted before observation completed"
                )
            while (
                not scheduler.complete.is_set()
                and scheduler.observation_revision() == revision
            ):
                await self.wait(scheduler, revision)
            self.resume(report)

        self.prepare_submission()
        context = begin_submission_mcp_phase(agent_session_id, report)
        if mapper is None:
            await self.submit(report, context)
        else:
            await self.map_report(mapper, report, context)
