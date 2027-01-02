"""Import-safe agent settings. The config layer supplies the provider rules."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, get_args

Provider = Literal["openai", "anthropic", "deepseek", "custom"]
ALL_PROVIDERS: frozenset[Provider] = frozenset(get_args(Provider))


@dataclass(frozen=True)
class AgentMetadata:
    """Everything NIKA needs to know to run an agent.

    ``class_path`` is a ``module:Class`` path, imported only inside the
    agent's sandbox. The class receives the keyword arguments it declares
    among ``session_id``, ``model``, ``llm_provider``, ``max_steps``,
    ``reasoning_effort``, ``max_tokens``, and ``stream_output``.
    """

    id: str
    class_path: str
    providers: frozenset[str] = ALL_PROVIDERS
    # Client family for compatible endpoints (DeepSeek and custom).
    credential_family: Literal["openai", "anthropic"] = "openai"
    requires_provider: bool = True
    # Whether a Claude or ChatGPT subscription login on the host can stand in
    # for the provider's API key. Only the Codex and Claude harnesses support
    # it; every other agent needs an API key.
    subscription: bool = False
    supports_max_tokens: bool = True
    # Generation API used by the harness; Anthropic-family clients use Messages.
    model_api: Literal["chat_completions", "responses"] = "chat_completions"
    # ``agent.reasoning_effort`` used when neither the CLI nor the run config
    # sets one. Built-in harnesses that apply the setting default to
    # ``medium``; added agents configure their own.
    default_reasoning_effort: str | None = None
    # Model used when neither the CLI nor agent.model sets one.
    default_model: str | None = None
    # Sandbox template (``codex``, ``claude``, ``shell``); ``None`` runs the
    # agent in the NIKA process (test-only agents that need host state).
    template: str | None = "shell"
    # Frozen Python packages installed into the sandbox (see
    # :mod:`nika.agents.sandbox.wheels`), then extra pip requirements of an
    # added agent, installed from PyPI.
    requirements: str = "runtime"
    packages: tuple[str, ...] = ()
    # Python version specifier the agent's interpreter must satisfy (PEP 440,
    # e.g. ">=3.12,<3.14"); ``None`` accepts the sandbox template's Python.
    requires_python: str | None = None
    # Extra hosts an added agent's sandbox may reach while it is prepared.
    egress: tuple[str, ...] = ()
    # Pinned npm CLIs staged on the host into the workspace (see
    # :mod:`nika.agents.sandbox.npm`). Empty for agents that need none.
    npm_packages: tuple[str, ...] = ()
    # builtin, custom (src/agent/custom), user (nika agent add), or import path.
    source: str = "builtin"
    # Added project directory, copied into the sandbox next to the agent package.
    import_root: str | None = None

    supports_sampling: bool = False
    claude_init_timeout_ms: int | None = None
    codex_custom_context: bool = False
