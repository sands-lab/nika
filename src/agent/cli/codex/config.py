"""Shared Codex workspace, credentials and provider configuration."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from agent.llm.endpoints import openai_base_url
from agent.runtime.contract import ENV_OPENAI_API_KEY, ENV_OPENAI_BASE_URL
from agent.utils.mcp_client import mcp_read_timeout_seconds
from agent.utils.skills import prepare_codex_workspace

_CODEX_REASONING_EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh")


def validate_reasoning_effort(reasoning_effort: str | None) -> None:
    if (
        reasoning_effort is not None
        and reasoning_effort not in _CODEX_REASONING_EFFORT_LEVELS
    ):
        raise ValueError(
            "reasoning_effort must be one of "
            f"{_CODEX_REASONING_EFFORT_LEVELS}, got {reasoning_effort!r}"
        )


def codex_env(*, codex_home: str | Path) -> dict[str, str]:
    """The sandbox environment with Codex's home isolated to *codex_home*."""
    return {**os.environ, "CODEX_HOME": str(codex_home)}


def write_codex_auth(codex_home: Path) -> None:
    """Write ``auth.json`` for API-key mode from ``OPENAI_API_KEY``.

    The sandbox holds only a placeholder that a credential proxy replaces. A
    subscription leaves ``OPENAI_API_KEY`` unset, and Codex then uses the
    provider the sandbox runtime configured.
    """
    codex_home.mkdir(parents=True, exist_ok=True)
    dest = codex_home / "auth.json"
    api_key = os.environ.get(ENV_OPENAI_API_KEY, "").strip()
    if dest.exists() or dest.is_symlink() or not api_key:
        return
    dest.write_text(
        json.dumps({"OPENAI_API_KEY": api_key, "auth_mode": "apikey"}),
        encoding="utf-8",
    )
    dest.chmod(0o600)


def merge_native_codex_providers(config_path: Path) -> None:
    """Copy the model provider of the sandbox's own Codex config into *config_path*.

    A sandbox runtime may route a subscription through a provider it writes
    into its own Codex config (``$CODEX_HOME``, else ``~/.codex``); isolating
    ``CODEX_HOME`` would otherwise lose it.
    """
    native_home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
    native = Path(native_home) / "config.toml"
    if not native.is_file() or native.resolve() == config_path.resolve():
        return
    own = config_path.read_text(encoding="utf-8")
    # Keys the task config already sets win; TOML rejects a duplicate key.
    own_keys = {
        line.split("=", 1)[0].strip()
        for line in own.split("\n[", 1)[0].splitlines()
        if "=" in line
    }
    roots: list[str] = []
    providers: list[str] = []
    section = ""
    for line in native.read_text(encoding="utf-8").splitlines(keepends=True):
        text = line.strip()
        if text.startswith("["):
            section = text
        key = text.split("=", 1)[0].strip()
        if (
            not section
            and key in {"model_provider", "forced_login_method"}
            and key not in own_keys
        ):
            roots.append(line)
        elif section.startswith("[model_providers."):
            providers.append(line)
    if providers:
        config_path.write_text(
            "".join(roots) + own + "\n" + "".join(providers),
            encoding="utf-8",
        )


def model_provider_id(provider: str | None) -> str | None:
    """Return a non-reserved Codex provider id for custom/DeepSeek endpoints.

    Built-in ids ``openai`` / ``ollama`` / ``lmstudio`` are reserved; Codex also
    ignores ``OPENAI_BASE_URL`` for third-party hosts, so the worker registers a
    ``model_providers.*`` block and sets ``model_provider`` to this id. OpenAI
    gets one only when the sandbox has a base URL (a model proxy; see
    :func:`provider_base_url`).
    """
    if not provider or not str(provider).strip():
        return None
    match str(provider).strip().lower():
        case "custom":
            return "custom_llm"
        case "deepseek":
            return "deepseek_llm"
        case "openai":
            return "openai_llm"
        case _:
            return None


def provider_base_url(provider: str | None) -> str:
    """Resolve the Responses API base URL for a Codex custom/DeepSeek provider."""
    prov = (provider or "").strip().lower()
    if prov in ("deepseek", "custom"):
        return openai_base_url(prov) or ""
    return os.environ.get(ENV_OPENAI_BASE_URL, "").strip()


def _toml_string(value: str) -> str:
    # TOML basic strings also forbid an unescaped DEL.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _toml_key(name: str) -> str:
    return name if re.fullmatch(r"[a-zA-Z0-9_-]+", name) else _toml_string(name)


def build_mcp_toml(
    servers: dict,
    *,
    provider: str | None = None,
    tool_timeout_sec: float | None = None,
    model_context_window: int | None = None,
) -> str:
    """Serialise Codex ``config.toml``: approvals, optional provider, MCP servers.

    *tool_timeout_sec* bounds each MCP tool call, so a slow host tool returns a
    tool error to the agent before the stall timer kills Codex.
    """
    lines: list[str] = [
        'approval_policy = "never"',
        'sandbox_mode = "workspace-write"',
        # The agent reaches the network only through its MCP tools.
        'web_search = "disabled"',
    ]
    if model_context_window is not None:
        lines.extend(
            [
                f"model_context_window = {model_context_window}",
                f"model_auto_compact_token_limit = {model_context_window * 9 // 10}",
            ]
        )
    provider_id = model_provider_id(provider)
    resolved_base = provider_base_url(provider)
    if provider_id and resolved_base:
        lines.append(f'model_provider = "{provider_id}"')
    lines.extend(
        [
            "",
            "[sandbox_workspace_write]",
            "network_access = true",
            "",
        ]
    )
    # Custom / local models often ignore Responses ``namespace`` tools and emit
    # bare nested names (``exec_shell``). Without this feature Codex
    # returns ``unsupported call: <short name>`` and never hits MCP.
    # Keep this off for OpenAI-hosted models that already emit namespace calls.
    if (provider or "").strip().lower() == "custom":
        lines.extend(
            [
                "[features]",
                "non_prefixed_mcp_tool_names = true",
                "",
            ]
        )
        # Top-level key: TOML puts keys after a table header into that table.
        lines.insert(0, "suppress_unstable_features_warning = true")
    if provider_id and resolved_base:
        # Codex requires Responses wire_api; chat is rejected on current builds.
        lines.extend(
            [
                f"[model_providers.{provider_id}]",
                f'name = "{provider_id}"',
                f"base_url = {_toml_string(resolved_base)}",
                'env_key = "OPENAI_API_KEY"',
                'wire_api = "responses"',
                "",
            ]
        )
    for name, srv in servers.items():
        table = f"mcp_servers.{_toml_key(name)}"
        lines.append(f"[{table}]")
        if tool_timeout_sec is not None:
            lines.append(f"tool_timeout_sec = {float(tool_timeout_sec)}")
        if srv.get("transport") == "http":
            # Missing gateway tools must fail startup before the model runs.
            lines.append(f"url = {_toml_string(srv['url'])}")
            lines.append("required = true")
            section, entries = "http_headers", srv.get("headers")
        else:
            lines.append(f"command = {_toml_string(srv['command'])}")
            args = ", ".join(map(_toml_string, srv["args"]))
            lines.append(f"args = [{args}]")
            section, entries = "env", srv.get("env")
        lines.append('default_tools_approval_mode = "approve"')
        if entries:
            lines.append(f"\n[{table}.{section}]")
            for key, value in entries.items():
                lines.append(f"{_toml_key(key)} = {_toml_string(value)}")
        lines.append("")
    return "\n".join(lines)


def prepare_workspace(workspace: Path, home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    if not (workspace / ".git").exists():
        subprocess.run(
            ["git", "init", "-q"], cwd=workspace, check=True, capture_output=True
        )
    write_codex_auth(home)
    prepare_codex_workspace(workspace)


def write_mcp_config(home: Path, servers: dict, provider: str, *, cli: bool) -> None:
    config_path = home / "config.toml"
    window = (
        os.environ.get("MODEL_CONTEXT_WINDOW") if cli and provider == "custom" else None
    )
    config_path.write_text(
        build_mcp_toml(
            servers,
            provider=provider,
            tool_timeout_sec=mcp_read_timeout_seconds(),
            model_context_window=int(window) if window else None,
        ),
        encoding="utf-8",
    )
    if cli and provider == "openai":
        merge_native_codex_providers(config_path)
