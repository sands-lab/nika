"""Run DeepSeek Harness with an isolated headless profile and phase-specific MCP tools."""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Any

from agent.cli.dsh.config import (
    ENV_DEEPSEEK_API_KEY,
    dsh_env,
    map_dsh_effort,
    resolve_dsh_command,
)
from agent.cli.model_metadata import model_context_window
from agent.cli.worker_common import (
    MaxStepsReached,
    ResponseWorker,
    parse_stdout_event,
    run_cli,
)
from agent.runtime.contract import ENV_OPENAI_BASE_URL
from agent.utils.skills import prepare_codex_workspace

MCP_CLIENT_PLUGIN = "@deepseek-ai/dsh-mcp-client"
MCP_SERVER_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")
MCP_SERVER_NAME_MAX = 32
# Route name registered on ``dsh-llm-pi-ai`` for the sandbox model proxy.
PROXY_PROVIDER = "proxy"
# Match the host MCP read timeout and OpenCode's remote MCP timeout (120 s).
MCP_TOOL_TIMEOUT_MS = 120_000


def _is_max_steps_refusal(stderr_text: str) -> bool:
    """True when the host model proxy refused a request past ``max_steps``."""
    return "LLM request budget (max_steps)" in (stderr_text or "")


def is_model_response_start(event: dict) -> bool:
    """Return True when a ``--json`` event begins a new model response.

    Headless ``status`` events with ``phase=step_start`` match one LLM call.
    The same call also emits ``turn_start``; counting both would double
    ``max_steps``.
    """
    return event.get("type") == "status" and event.get("phase") == "step_start"


def sanitize_mcp_server_name(name: str, used: set[str] | None = None) -> str:
    """Return a unique ``serverName`` matching ``[A-Za-z0-9_-]{1,32}``.

    The MCP client rejects longer names, so ``kathara_base_mcp_server`` is
    shortened by dropping a trailing ``_mcp_server`` suffix.
    """
    trimmed = re.sub(r"_mcp_server$", "", name)
    trimmed = MCP_SERVER_NAME_RE.sub("_", trimmed).strip("_") or "mcp"
    base = trimmed[:MCP_SERVER_NAME_MAX]
    if used is None:
        return base
    candidate = base
    suffix = 2
    while candidate in used:
        extra = f"_{suffix}"
        candidate = (base[: MCP_SERVER_NAME_MAX - len(extra)] + extra)[
            :MCP_SERVER_NAME_MAX
        ]
        suffix += 1
    used.add(candidate)
    return candidate


def _mcp_entries(servers: dict) -> list[dict[str, Any]]:
    used: set[str] = set()
    entries: list[dict[str, Any]] = []
    for name, srv in servers.items():
        if srv.get("transport") != "http" or not srv.get("url"):
            continue
        server_name = sanitize_mcp_server_name(name, used)
        config: dict[str, Any] = {
            "serverName": server_name,
            "transport": "streamable-http",
            "url": srv["url"],
            "toolCallTimeoutMs": MCP_TOOL_TIMEOUT_MS,
            "failOnStartupError": True,
        }
        headers = srv.get("headers") or {}
        if headers:
            config["headers"] = dict(headers)
        entries.append(
            {
                "id": f"mcp-{server_name}",
                "name": MCP_CLIENT_PLUGIN,
                "config": config,
            }
        )
    return entries


def build_headless_patch(
    servers: dict,
    *,
    model: str,
    base_url: str | None = None,
    reasoning_effort: str | None = None,
    max_tokens: int | None = None,
) -> str:
    """Serialise a headless-profile ``cordis.patch.yml`` for one phase."""
    ops: list[dict[str, Any]] = []
    mcp_rows = _mcp_entries(servers)
    if mcp_rows:
        ops.append({"insert": mcp_rows})

    effort = map_dsh_effort(reasoning_effort)
    resolved_base = (base_url or "").strip() or os.environ.get(
        ENV_OPENAI_BASE_URL, ""
    ).strip()

    # The native adapter speaks DeepSeek Messages, not the sandbox OpenAI
    # proxy. Keep its shipped identity; route the run through llm-pi-ai.
    deepseek_cfg: dict[str, Any] = {"apiKeyEnv": ENV_DEEPSEEK_API_KEY}
    if effort is not None:
        deepseek_cfg["reasoningEffort"] = effort
    ops.append({"id": "llm-deepseek", "config": deepseek_cfg})

    proxy: dict[str, Any] = {
        "apiKeyEnv": ENV_DEEPSEEK_API_KEY,
        "api": "openai-completions",
        "models": [{"id": model}],
    }
    if window := model_context_window(
        resolved_base, model, os.environ.get("OPENAI_API_KEY", "")
    ):
        proxy["models"][0]["contextWindow"] = window
    if resolved_base:
        proxy["baseURL"] = resolved_base
    if effort is not None:
        proxy["reasoning"] = effort
        proxy["models"][0]["reasoningEfforts"] = {
            effort: "xhigh" if reasoning_effort == "xhigh" else effort
        }
    if max_tokens is not None:
        proxy["defaultMaxTokens"] = max_tokens
    ops.append({"id": "llm-pi-ai", "config": {"providers": {PROXY_PROVIDER: proxy}}})

    default_model: dict[str, Any] = {"provider": PROXY_PROVIDER, "model": model}
    if effort is not None:
        default_model["reasoningEffort"] = effort
    ops.append({"id": "agent-default-model", "config": default_model})
    ops.append({"id": "approval", "config": {"policy": "never"}})
    # Search/fetch plugins default to the public DeepSeek endpoint.
    ops.append({"id": "tool-web", "disabled": True})
    ops.append({"id": "web-search-deepseek", "disabled": True})
    ops.append({"id": "web-deepseek-api", "disabled": True})
    # JSON is valid YAML. Quote arbitrary HTTP header names without adding
    # a YAML dependency to the agent sandbox.
    return json.dumps(ops, indent=2, ensure_ascii=False) + "\n"


class DshWorker(ResponseWorker):
    model_label = "DeepSeek Harness"
    workspace_name = "dsh_workspace"

    def __post_init__(self) -> None:
        super().__post_init__()
        map_dsh_effort(self.reasoning_effort)
        self._dsh_home = self.workspace / ".dsh_home"
        self._patch_path = self._dsh_home / "profiles" / "headless" / "cordis.patch.yml"

    def _reset_stream(self) -> None:
        super()._reset_stream()
        self._final_text = ""
        self._error_message = ""

    def _setup_workspace(self) -> None:
        self.workspace.mkdir(parents=True, exist_ok=True)
        self._dsh_home.mkdir(parents=True, exist_ok=True)
        prepare_codex_workspace(self.workspace)

    def _write_profile_patch(self) -> None:
        servers = self.mcp_servers()
        self._patch_path.parent.mkdir(parents=True, exist_ok=True)
        base_url = os.environ.get(ENV_OPENAI_BASE_URL, "").strip()
        self._patch_path.write_text(
            build_headless_patch(
                servers,
                model=self.required_model(),
                base_url=base_url,
                reasoning_effort=self.reasoning_effort,
                max_tokens=self.max_tokens,
            ),
            encoding="utf-8",
        )

    def _ensure_headless_profile(self, *, dsh_bin: str, env: dict[str, str]) -> None:
        """Initialize the shipped headless profile on first use, if needed."""
        marker = self._dsh_home / "profiles" / "headless" / "package.json"
        if marker.is_file():
            return
        try:
            subprocess.run(
                [dsh_bin, "--profile", "headless", "--help"],
                env=env,
                cwd=str(self.workspace),
                check=False,
                capture_output=True,
                timeout=120,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
            self._logger.log(
                "profile_init",
                {"error": str(exc), "phase": self.phase},
            )

    async def run(self, prompt: str) -> str:
        """Execute headless ``dsh`` and return the final assistant message.

        Returns an ``"ERROR: ..."`` string on subprocess failure. The
        two-phase agent treats diagnosis ``ERROR:`` results as hard failures
        and skips submission.
        """
        self._setup_workspace()
        self._reset_stream()
        env = dsh_env(dsh_home=self._dsh_home, session_dir=self.session_dir)
        dsh_bin = resolve_dsh_command(self.session_dir, path=env.get("PATH"))
        if dsh_bin is None:
            return self._missing_cli("dsh")

        self._ensure_headless_profile(dsh_bin=dsh_bin, env=env)
        # Write after init so a template copy cannot clobber the phase patch.
        self._write_profile_patch()

        cmd = [dsh_bin, "--profile", "headless", "--json", prompt]
        self._log_command(cmd)
        try:
            returncode, stderr_text = await run_cli(
                cmd, env=env, cwd=self.workspace, handle_line=self._handle_stdout_line
            )
        except FileNotFoundError:
            return self._missing_cli("dsh")
        except MaxStepsReached:
            return self._step_limit_report()
        if returncode and _is_max_steps_refusal(stderr_text):
            return self._step_limit_report()
        self._flush_response()
        return self._report_exit(
            returncode,
            stderr_text,
            (self._final_text or self._last_assistant_text).strip(),
            empty_error="no result event captured",
            detail=self._error_message,
        )

    def _handle_stdout_line(self, raw: str) -> None:
        event = parse_stdout_event(raw, stream_output=self.stream_output)
        if event is not None:
            self._log_dsh_event(event)

    def _flush_response(self, usage: Any | None = None) -> str:
        text = super()._flush_response(usage)
        if text.strip():
            self._last_assistant_text = text
        return text

    def _log_dsh_event(self, event: dict) -> None:
        event_type = event.get("type", "dsh_event")

        if is_model_response_start(event):
            self._start_response()
            return

        if event_type in {"tool_call", "tool_result"}:
            self._log_tool_event(event)
            return

        if event_type == "text":
            text = str(event.get("text") or "")
            if text:
                self._response_text.append(text)
                self._last_assistant_text = "\n".join(self._response_text)
            return
        if event_type == "thinking":
            text = str(event.get("text") or "")
            if text:
                self._response_reasoning.append(text)
            return
        if event_type == "status":
            if event.get("phase") in {"step_end", "turn_end"}:
                self._flush_response(event.get("usage"))
            return
        if event_type == "final":
            text = str(event.get("text") or "").strip()
            if text:
                self._final_text = text
                self._last_assistant_text = text
            return
        if event_type == "error":
            self._error_message = str(event.get("message") or event.get("error") or "")

        self._logger.log(event_type, {"dsh_event": event})

    def _log_tool_event(self, event: dict) -> None:
        tool = str(event.get("tool") or event.get("name") or "")
        call_id = event.get("callId") or event.get("call_id") or event.get("id")
        arguments = event.get("input")
        if event["type"] == "tool_call":
            if arguments is None:
                arguments = event.get("arguments")
            self._start_tool(tool, call_id, arguments)
            return
        result = event.get("result")
        if result is None:
            result = event.get("output")
        output = (
            result
            if isinstance(result, str)
            else json.dumps(result, ensure_ascii=False)
        )
        status = str(event.get("status") or "").lower()
        self._finish_tool(
            tool,
            call_id,
            arguments,
            output,
            error=output if status in {"failed", "error"} else None,
        )
