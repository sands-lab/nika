"""OpenAI Codex SDK troubleshooting agent."""

from agent.cli.codex.agent import CodexAgent
from agent.sdk.codex_sdk.worker import CodexSdkWorker


class CodexSdkAgent(CodexAgent):
    worker_class = CodexSdkWorker
