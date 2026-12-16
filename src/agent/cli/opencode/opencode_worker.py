"""Run OpenCode with an isolated configuration and count each model response once."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any, Literal

from agent.cli.model_metadata import model_context_window
from agent.cli.worker_common import (
    MaxStepsReached,
    ResponseWorker,
    parse_stdout_event,
    run_cli,
)
from agent.llm.endpoints import (
    ENV_ANTHROPIC_API_KEY,
    ENV_ANTHROPIC_BASE_URL,
    ENV_OPENAI_API_KEY,
    ENV_OPENAI_BASE_URL,
    openai_api_key,
    openai_base_url,
)
from agent.runtime.contract import REASONING_EFFORT_LEVELS
from agent.utils.skills import prepare_skill_workspace

PROVIDER_ID = "endpoint"
NPM_BIN_DIRNAME = Path(".npm-prefix") / "bin"
SKILLS_DEST = Path(".opencode") / "skills"
# OpenCode's default MCP fetch timeout is 5 s; diagnosis tools need longer.
MCP_TIMEOUT_MS = 120_000


def map_opencode_variant(reasoning_effort: str | None) -> str | None:
    """Map the run's reasoning_effort to OpenCode ``--variant``.

    Returns ``None`` when the flag should be omitted (unset or ``none``).
    ``xhigh`` maps to OpenCode's ``max``.
    """
    if reasoning_effort is None or reasoning_effort == "none":
        return None
    if reasoning_effort not in REASONING_EFFORT_LEVELS:
        raise ValueError(
            f"reasoning_effort must be one of {REASONING_EFFORT_LEVELS}, "
            f"got {reasoning_effort!r}"
        )
    if reasoning_effort == "xhigh":
        return "max"
    return reasoning_effort


def opencode_model_ref(model: str) -> str:
    """Return ``endpoint/<model>`` for ``opencode run --model``."""
    prefix = f"{PROVIDER_ID}/"
    if model.startswith(prefix):
        return model
    return f"{prefix}{model}"


def _is_http_server(srv: dict) -> bool:
    return srv.get("transport") == "http" or "url" in srv


def build_mcp_section(servers: dict) -> dict[str, dict[str, Any]]:
    """Remote MCP entries for ``opencode.json`` (current-phase HTTP servers)."""
    mcp: dict[str, dict[str, Any]] = {}
    for name, srv in servers.items():
        if not _is_http_server(srv):
            continue
        entry: dict[str, Any] = {
            "type": "remote",
            "url": srv["url"],
            "enabled": True,
            "timeout": MCP_TIMEOUT_MS,
            "oauth": False,
        }
        if srv.get("headers"):
            entry["headers"] = srv["headers"]
        mcp[name] = entry
    return mcp


def _anthropic_sdk_base_url(url: str) -> str:
    """Return an Anthropic SDK base URL that already includes ``/v1``."""
    text = (url or "").strip().rstrip("/")
    if not text or text.endswith("/v1"):
        return text
    return f"{text}/v1"


def build_provider_section(
    *,
    llm_provider: str,
    model: str,
    max_tokens: int | None = None,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """Custom ``endpoint`` provider that uses the sandbox model variables."""
    provider = (llm_provider or "").strip().lower()
    prefix = f"{PROVIDER_ID}/"
    model_id = model[len(prefix) :] if model.startswith(prefix) else model
    if provider == "anthropic":
        npm = "@ai-sdk/anthropic"
        # ``@ai-sdk/anthropic`` posts to ``{baseURL}/messages``. The sandbox
        # model proxy (and Anthropic-compatible gateways) serve ``/v1/messages``.
        base_url = _anthropic_sdk_base_url(
            os.environ.get(ENV_ANTHROPIC_BASE_URL, "").strip()
        )
        api_key = os.environ.get(ENV_ANTHROPIC_API_KEY, "").strip()
        key_env = ENV_ANTHROPIC_API_KEY
    else:
        npm = "@ai-sdk/openai-compatible"
        base_url = (openai_base_url(provider) or "").strip() or os.environ.get(
            ENV_OPENAI_BASE_URL, ""
        ).strip()
        api_key = (openai_api_key(provider) or "").strip()
        key_env = ENV_OPENAI_API_KEY

    options: dict[str, Any] = {}
    if base_url:
        options["baseURL"] = base_url
    options["apiKey"] = api_key or f"{{env:{key_env}}}"

    model_cfg: dict[str, Any] = {"name": model_id}
    window = (
        model_context_window(base_url, model_id, api_key)
        if provider == "custom"
        else None
    )
    if window is not None or max_tokens is not None:
        # OpenCode requires both context and output when a limit is supplied.
        model_cfg["limit"] = {
            "context": window or 128_000,
            "output": min(
                max_tokens if max_tokens is not None else 32_000, window or 128_000
            ),
        }
    if provider == "custom" and reasoning_effort not in (None, "none"):
        model_cfg["reasoning"] = True
        model_cfg["variants"] = {
            map_opencode_variant(reasoning_effort): {
                "reasoningEffort": reasoning_effort
            }
        }

    return {
        PROVIDER_ID: {
            "npm": npm,
            "name": PROVIDER_ID,
            "options": options,
            "models": {model_id: model_cfg},
        }
    }


def build_opencode_config(
    servers: dict,
    *,
    llm_provider: str,
    model: str,
    max_tokens: int | None = None,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """Full ``opencode.json`` body for one phase."""
    return {
        "autoupdate": False,
        "model": opencode_model_ref(model),
        "permission": {"*": "allow"},
        "provider": build_provider_section(
            llm_provider=llm_provider,
            model=model,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
        ),
        "mcp": build_mcp_section(servers),
    }


def is_model_response_start(event: dict) -> bool:
    """True when a JSONL event starts a new model response (one ``max_steps`` unit)."""
    return event.get("type") == "step_start"


class OpenCodeWorker(ResponseWorker):
    model_label = "OpenCode"
    workspace_name = "opencode_workspace"

    def __post_init__(self) -> None:
        super().__post_init__()
        map_opencode_variant(self.reasoning_effort)
        self._config_path = self.workspace / "opencode.json"

    def _reset_stream(self) -> None:
        super()._reset_stream()
        self._tool_states: dict[
            tuple[str | int, str], Literal["started", "finished"]
        ] = {}
        self._session_error = ""

    def _setup_workspace(self) -> None:
        self.workspace.mkdir(parents=True, exist_ok=True)
        prepare_skill_workspace(self.workspace, SKILLS_DEST)
        servers = self.mcp_servers()
        config = build_opencode_config(
            servers,
            llm_provider=self.llm_provider,
            model=self.required_model(),
            max_tokens=self.max_tokens,
            reasoning_effort=self.reasoning_effort,
        )
        self._config_path.write_text(
            json.dumps(config, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def _npm_bin_dir(self) -> Path:
        return self.session_dir / NPM_BIN_DIRNAME

    def _opencode_env(self) -> dict[str, str]:
        """Sandbox environment with OpenCode home and config isolated."""
        env = dict(os.environ)
        npm_bin = str(self._npm_bin_dir())
        env["PATH"] = npm_bin + os.pathsep + env.get("PATH", "")
        env["HOME"] = str(self.workspace)
        env["XDG_CONFIG_HOME"] = str(self.workspace / ".config")
        env["XDG_DATA_HOME"] = str(self.workspace / ".local" / "share")
        env["OPENCODE_CONFIG"] = str(self._config_path)
        env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
        if self.max_tokens is not None:
            env["OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"] = str(self.max_tokens)
        return env

    def _build_command(self, prompt: str) -> list[str]:
        cmd = [
            "opencode",
            "run",
            "--auto",
            "--format",
            "json",
            "--model",
            opencode_model_ref(self.required_model()),
        ]
        variant = map_opencode_variant(self.reasoning_effort)
        if variant:
            cmd += ["--variant", variant]
        cmd.append(prompt)
        return cmd

    async def run(self, prompt: str) -> str:
        """Execute ``opencode run`` and return the final assistant message.

        Returns an ``"ERROR: ..."`` string on subprocess failure. The
        two-phase agent treats diagnosis ``ERROR:`` results as hard failures
        and skips submission.
        """
        self._setup_workspace()
        self._reset_stream()
        env = self._opencode_env()
        if shutil.which("opencode", path=env.get("PATH")) is None:
            return self._missing_cli("opencode")

        cmd = self._build_command(prompt)
        self._log_command(cmd)
        try:
            returncode, stderr_text = await run_cli(
                cmd, env=env, cwd=self.workspace, handle_line=self._handle_stdout_line
            )
        except MaxStepsReached:
            return self._step_limit_report()
        except FileNotFoundError:
            return self._missing_cli("opencode")

        self._flush_response()
        return self._report_exit(
            returncode,
            stderr_text,
            self._last_assistant_text,
            empty_error="no assistant text captured",
            session_error=self._session_error,
        )

    def _handle_stdout_line(self, raw: str) -> None:
        event = parse_stdout_event(raw, stream_output=self.stream_output)
        if event is not None:
            self._observe_event(event)

    def _observe_event(self, event: dict) -> None:
        event_type = event.get("type", "")
        if is_model_response_start(event):
            self._start_response()
            return
        if event_type == "step_finish":
            self._on_step_finish(event)
            return
        if event_type == "tool_use":
            self._on_tool_use(event)
            return
        if event_type == "text":
            self._on_text(event)
            return
        if event_type == "reasoning":
            self._on_reasoning(event)
            return
        if event_type == "error":
            self._on_error(event)
            return
        self._logger.log(event_type or "opencode_event", {"opencode_event": event})

    def _on_step_finish(self, event: dict) -> None:
        part = event.get("part") or {}
        tokens = part.get("tokens") or {}
        usage = {
            "input_tokens": tokens.get("input"),
            "output_tokens": tokens.get("output"),
            "reasoning_tokens": tokens.get("reasoning"),
        }
        self._flush_response(usage)

    def _on_text(self, event: dict) -> None:
        part = event.get("part") or {}
        text = str(part.get("text") or "").strip()
        if not text:
            return
        self._last_assistant_text = text
        self._response_text.append(text)

    def _on_reasoning(self, event: dict) -> None:
        part = event.get("part") or {}
        text = str(part.get("text") or "").strip()
        if text:
            self._response_reasoning.append(text)

    def _on_error(self, event: dict) -> None:
        error = event.get("error") or {}
        if isinstance(error, str) and error.strip():
            self._session_error = error.strip()
        else:
            data = error.get("data") if isinstance(error, dict) else None
            message = ""
            if isinstance(data, dict):
                message = str(data.get("message") or "")
            if not message and isinstance(error, dict):
                message = str(error.get("message") or error.get("name") or "")
            if message:
                self._session_error = message
        if self._session_error:
            self._logger.log(
                "error",
                {"error": self._session_error, "opencode_event": event},
            )

    def _on_tool_use(self, event: dict) -> None:
        part = event.get("part") or {}
        tool = str(part.get("tool") or "")
        call_id = part.get("callID") or part.get("id")
        state = part.get("state") or {}
        tool_input = state.get("input")
        status = str(state.get("status") or "")
        output = state.get("output")
        failed = status == "error" or state.get("error") is not None
        # Providers can number calls from zero again on each model response.
        message_id = part.get("messageID")
        scope = str(message_id) if message_id else self._response_count
        call_key = (scope, str(call_id or ""))
        if self._tool_states.get(call_key) == "finished":
            return
        if call_key not in self._tool_states:
            self._start_tool(tool, call_id, tool_input)
            if call_id:
                self._tool_states[call_key] = "started"
        in_progress = (
            not failed
            and output is None
            and status in {"", "pending", "running", "start"}
        )
        if in_progress:
            return

        if call_id:
            self._tool_states[call_key] = "finished"
        if output is None and state.get("error") is not None:
            output = str(state["error"])
        error = str(state.get("error") or status) if failed else None
        if not failed:
            exit_code = (state.get("metadata") or {}).get("exit")
            if exit_code is not None and exit_code != 0:
                error = f"exit_code={exit_code}"
        self._finish_tool(
            tool,
            call_id,
            tool_input,
            output if output is not None else "",
            error=error,
        )
