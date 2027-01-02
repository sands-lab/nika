"""DeepSeek Harness CLI troubleshooting agent."""

from agent.cli.agent import WorkerAgent
from agent.cli.dsh.dsh_worker import DshWorker


class DshAgent(WorkerAgent):
    worker_class = DshWorker
