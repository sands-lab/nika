"""OpenCode CLI troubleshooting agent."""

from agent.cli.agent import WorkerAgent
from agent.cli.opencode.opencode_worker import OpenCodeWorker


class OpenCodeAgent(WorkerAgent):
    worker_class = OpenCodeWorker
