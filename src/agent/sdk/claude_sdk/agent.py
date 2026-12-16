"""Claude Agent SDK troubleshooting agent."""

from agent.cli.agent import WorkerAgent
from agent.sdk.claude_sdk.worker import ClaudeSdkWorker


class ClaudeSdkAgent(WorkerAgent):
    worker_class = ClaudeSdkWorker
