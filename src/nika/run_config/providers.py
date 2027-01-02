"""Provider allowlists and validation shared by run config and agent registry."""

from __future__ import annotations

from typing import Literal, Required, TypedDict

SUPPORTED_PROVIDERS: tuple[str, ...] = ("openai", "anthropic", "deepseek", "custom")
ALL_PROVIDERS: frozenset[str] = frozenset(SUPPORTED_PROVIDERS)

_OPENAI_COMPAT_PROVIDERS: frozenset[str] = frozenset({"openai", "deepseek", "custom"})
_ANTHROPIC_COMPAT_PROVIDERS: frozenset[str] = frozenset(
    {"anthropic", "deepseek", "custom"}
)


# Run configuration must not import nika.agents. Keep the built-in declarations
# here as data so provider validation and AgentSpec use the same records.
class _Builtin(TypedDict, total=False):
    id: Required[str]
    class_path: Required[str]
    providers: frozenset[str]
    requires_provider: bool
    supports_sampling: bool
    default_reasoning_effort: str
    default_model: str
    subscription: bool
    credential_family: Literal["openai", "anthropic"]
    supports_max_tokens: bool
    model_api: Literal["chat_completions", "responses"]
    template: str | None
    requirements: str
    npm_packages: tuple[str, ...]
    claude_init_timeout_ms: int
    codex_custom_context: bool


BUILTIN_AGENT_METADATA = (
    _Builtin(
        id="byo.langgraph",
        supports_sampling=True,
        default_reasoning_effort="medium",
        class_path="agent.byo.langgraph.react_agent:BasicReActAgent",
        requirements="langgraph",
    ),
    _Builtin(
        id="byo.mcp_agent",
        supports_sampling=True,
        default_reasoning_effort="medium",
        class_path="agent.byo.mcp_agent.agent:McpAgent",
        requirements="mcp_agent",
    ),
    _Builtin(
        id="byo.autogen",
        default_reasoning_effort="medium",
        class_path="agent.byo.autogen.agent:AutogenAgent",
        requirements="autogen",
    ),
    _Builtin(
        id="cli.codex",
        providers=_OPENAI_COMPAT_PROVIDERS,
        codex_custom_context=True,
        default_reasoning_effort="medium",
        subscription=True,
        class_path="agent.cli.codex.agent:CodexCliAgent",
        supports_max_tokens=False,
        model_api="responses",
        template="codex",
    ),
    _Builtin(
        id="cli.claude",
        providers=_ANTHROPIC_COMPAT_PROVIDERS,
        default_reasoning_effort="medium",
        subscription=True,
        class_path="agent.cli.claude.agent:ClaudeAgent",
        credential_family="anthropic",
        template="claude",
    ),
    _Builtin(
        id="cli.opencode",
        default_reasoning_effort="medium",
        class_path="agent.cli.opencode.agent:OpenCodeAgent",
        template="shell",
        npm_packages=("opencode-ai@1.19.3",),
    ),
    _Builtin(
        id="cli.dsh",
        providers=_OPENAI_COMPAT_PROVIDERS,
        default_reasoning_effort="medium",
        class_path="agent.cli.dsh.agent:DshAgent",
        template="shell",
        npm_packages=("@deepseek-ai/dsh@0.2.1-rc.2",),
    ),
    _Builtin(
        id="sdk.codex_sdk",
        providers=_OPENAI_COMPAT_PROVIDERS,
        default_reasoning_effort="medium",
        subscription=True,
        class_path="agent.sdk.codex_sdk.agent:CodexSdkAgent",
        supports_max_tokens=False,
        model_api="responses",
        requirements="codex_sdk",
    ),
    _Builtin(
        id="sdk.claude_sdk",
        providers=_ANTHROPIC_COMPAT_PROVIDERS,
        claude_init_timeout_ms=300_000,
        default_reasoning_effort="medium",
        subscription=True,
        class_path="agent.sdk.claude_sdk.agent:ClaudeSdkAgent",
        credential_family="anthropic",
        requirements="claude_sdk",
    ),
    _Builtin(
        id="community.sade",
        providers=_ANTHROPIC_COMPAT_PROVIDERS,
        claude_init_timeout_ms=300_000,
        subscription=True,
        class_path="agent.community.sade.agent:SadeAgent",
        credential_family="anthropic",
        supports_max_tokens=False,
        requirements="claude_sdk",
    ),
    _Builtin(
        id="mock",
        requires_provider=False,
        class_path="nika.agents.mock.mock_agent:MockAgent",
        supports_max_tokens=False,
        default_model="mock",
        template=None,
    ),
    _Builtin(
        id="oracle",
        requires_provider=False,
        class_path="nika.agents.oracle.agent:OracleAgent",
        supports_max_tokens=False,
        default_model="oracle",
        template=None,
    ),
)


def _provider_rules(entries: tuple[_Builtin, ...]) -> dict[str, frozenset[str] | None]:
    rules: dict[str, frozenset[str] | None] = {}
    for entry in entries:
        name = entry["id"]
        if not name or name != name.strip().lower() or name in rules:
            raise ValueError(f"Invalid or duplicate built-in agent ID: {name!r}")
        rules[name] = (
            entry.get("providers", ALL_PROVIDERS)
            if entry.get("requires_provider", True)
            else None
        )
    return rules


BUILTIN_AGENT_PROVIDERS = _provider_rules(BUILTIN_AGENT_METADATA)


def resolve_agent_provider_rules(
    agent_type: str,
) -> tuple[frozenset[str] | None, bool]:
    """Return ``(allowed_providers, requires_provider)`` for *agent_type*.

    For built-in agents this resolves without importing ``nika.agents``.
    """
    key = agent_type.strip().lower()
    if key in BUILTIN_AGENT_PROVIDERS:
        allowed = BUILTIN_AGENT_PROVIDERS[key]
        return (allowed, allowed is not None)
    return (None, True)


def validate_provider_name(
    agent_type: str,
    provider: str,
    *,
    allowed: frozenset[str] | None = None,
) -> str:
    """Normalize and validate *provider* for *agent_type*."""
    normalized = provider.strip().lower()
    if normalized not in SUPPORTED_PROVIDERS:
        raise ValueError(
            f"Unsupported LLM provider {provider!r}. "
            f"Choose one of: {', '.join(SUPPORTED_PROVIDERS)}."
        )
    if allowed is None:
        allowed, requires = resolve_agent_provider_rules(agent_type)
        if not requires:
            return normalized
    if allowed is not None and normalized not in allowed:
        raise ValueError(
            f"Provider {normalized!r} is not supported for agent {agent_type!r}. "
            f"Allowed: {', '.join(sorted(allowed))}."
        )
    return normalized
