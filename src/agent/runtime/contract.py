"""Files and settings shared by the host and an agent in its sandbox.

The host writes ``task.json`` into the agent workspace and starts
``python -m agent.runtime <phase>`` there. The agent reads everything it needs
from the workspace and the standard model client variables (``OPENAI_*`` or
``ANTHROPIC_*``); it never imports host code. The diagnosis step leaves
``report.json``; the host freezes it, writes ``submission_context.json``, and
starts the submission step.

From the agent package, the host imports only this module,
:mod:`agent.protocols` and :mod:`agent.runtime.task`. The mock and oracle
agents that the host stores with its own code also use the agent base class
and its trace logger.
"""

from __future__ import annotations

from agent.protocols import PHASES, SUBMISSION

# Absolute path of the agent workspace inside the sandbox.
ENV_WORKSPACE = "AGENT_WORKSPACE"

TASK_FILENAME = "task.json"
REPORT_FILENAME = "report.json"
SUBMISSION_CONTEXT_FILENAME = "submission_context.json"
# Event trace of both phases, one JSON object per line:
# ``{timestamp, phase, event, **payload}``.
MESSAGES_FILENAME = "messages.jsonl"
# Variables the runner exports before it imports the agent (credential
# placeholders and client settings that must not live in task.json).
RUNTIME_ENV_FILENAME = ".runtime_env.json"

# A phase result that starts with this prefix reports a failure.
ERROR_PREFIX = "ERROR:"

# MCP gateway headers: the opaque session handle and its access token.
SESSION_HEADER = "X-Session-Id"
SESSION_TOKEN_HEADER = "X-Session-Token"

# Task MCP server, the only server of the submission phase.
SUBMISSION_SERVER = "task_mcp_server"


def filter_phase_servers(servers: dict, phase: str) -> dict:
    """Keep only the MCP servers an agent may use in *phase*.

    The gateway enforces phase access too, but keeping the task server out of
    the diagnosis config also keeps the fault catalog out of the agent's tool
    inventory, and keeps diagnosis servers out of the submission config.
    """
    if phase not in PHASES:
        raise ValueError(f"phase must be one of {PHASES}, got {phase!r}")
    if phase == SUBMISSION:
        return {name: cfg for name, cfg in servers.items() if name == SUBMISSION_SERVER}
    return {name: cfg for name, cfg in servers.items() if name != SUBMISSION_SERVER}


# Values ``task.json`` accepts for ``reasoning_effort``. An agent may accept
# fewer and rejects the others.
REASONING_EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh")

# Model endpoint variables. The host points the standard client variables at
# the provider or at its model proxy; the agent reads only these.
ENV_OPENAI_API_KEY = "OPENAI_API_KEY"
ENV_OPENAI_BASE_URL = "OPENAI_BASE_URL"
ENV_ANTHROPIC_API_KEY = "ANTHROPIC_API_KEY"
ENV_ANTHROPIC_AUTH_TOKEN = "ANTHROPIC_AUTH_TOKEN"
ENV_ANTHROPIC_BASE_URL = "ANTHROPIC_BASE_URL"
ENV_DEEPSEEK_API_KEY = "DEEPSEEK_API_KEY"
ENV_DEEPSEEK_BASE_URL = "DEEPSEEK_BASE_URL"
# Claude subscription token (``claude setup-token``).
ENV_CLAUDE_CODE_OAUTH_TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"
# "1" when the host's model proxy, not the agent, enforces the request budget.
ENV_HOST_MODEL_BUDGET = "AGENT_HOST_MODEL_BUDGET"

DEEPSEEK_OPENAI_BASE_URL = "https://api.deepseek.com"
DEEPSEEK_ANTHROPIC_BASE_URL = "https://api.deepseek.com/anthropic"

# Key for unauthenticated OpenAI-compatible servers (client libraries require one).
UNAUTHENTICATED_API_KEY = "no-key"

SUPPORTED_PROVIDERS = ("openai", "anthropic", "deepseek", "custom")

# With skills enabled, the host copies the agent package's skill library to
# ``<workspace>/skills``.
SKILLS_DIRNAME = "skills"
# Skill that live tests plant in the staged library to check that skills load.
TEST_SKILL_NAME = "skill-loading-check"
