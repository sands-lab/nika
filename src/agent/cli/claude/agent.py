"""Claude Code troubleshooting agent."""

from agent.cli.agent import WorkerAgent
from agent.cli.claude.claude_worker import ClaudeWorker


class ClaudeAgent(WorkerAgent):
    worker_class = ClaudeWorker
