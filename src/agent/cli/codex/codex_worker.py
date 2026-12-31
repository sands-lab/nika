"""Drive one Codex CLI phase and translate its JSONL stream into agent events."""

import asyncio
import json
import re
from dataclasses import dataclass
from pathlib import Path

from agent.cli.codex.config import (
    codex_env,
    model_provider_id,
    prepare_workspace,
    provider_base_url,
    validate_reasoning_effort,
    write_mcp_config,
)
from agent.cli.model_budget import host_enforces_model_budget
from agent.cli.worker_common import (
    MaxStepsReached,
    ResponseWorker,
    parse_stdout_event,
    run_cli,
)

DEFAULT_STALL_TIMEOUT_S = 300
RECONNECT_STALL_TIMEOUT_S = 120


class CodexSubprocessStallError(Exception):
    """Raised when Codex stops making progress (e.g. reconnect loops)."""

    def __init__(self, *, stall_s: int, reconnect_failure: bool) -> None:
        self.stall_s = stall_s
        self.reconnect_failure = reconnect_failure
        reason = (
            "Codex reconnect attempts failed"
            if reconnect_failure
            else "no Codex progress"
        )
        super().__init__(f"stalled after {stall_s}s: {reason}")


class CodexFatalError(Exception):
    """Raised when Codex reports a non-retryable API/config failure."""


# Items that run a tool; their results go back to the model in a new response.
_TOOL_ITEM_TYPES = frozenset(
    {"mcp_tool_call", "command_execution", "file_change", "web_search"}
)


class _ResponseBoundary:
    """Infer model responses (LLM turns) from ``codex exec --json`` items.

    A response starts with the first item after all tool calls of the previous
    response finished. Tool calls that one response issues and Codex runs one
    after another therefore count as separate responses; parallel calls count
    once. This matches the other agents' unit (one model response per step)
    as closely as the ``codex exec`` event stream allows.
    """

    def __init__(self) -> None:
        self._pending_tools = 0
        self._awaiting_response = True

    def observe(self, event: dict) -> bool:
        """Update state for *event*; return True when it starts a new response."""
        event_type = event.get("type", "")
        if event_type not in {"item.started", "item.completed"}:
            return False
        item_type = (event.get("item") or {}).get("type")
        if item_type in {None, "error"}:
            return False
        started = False
        if self._awaiting_response:
            self._awaiting_response = False
            started = True
        if item_type in _TOOL_ITEM_TYPES:
            if event_type == "item.started":
                self._pending_tools += 1
            else:
                self._pending_tools = max(self._pending_tools - 1, 0)
                if self._pending_tools == 0:
                    self._awaiting_response = True
        return started


_HTTP_STATUS = re.compile(
    r"\b(?:status(?: code)?|http)[:=]?\s*(\d{3})\b"
    r"|\b(40[134])\s+(?:unauthorized|forbidden|not found)\b"
)


def _fatal_codex_error_message(event: dict) -> str | None:
    """Return the message when the event is a permanent API/config failure.

    Transient reconnect/timeout noise is ignored so the existing stall timer
    can still handle transport flakes.  Model-metadata fallback warnings are
    also ignored — they are not fatal by themselves.
    """
    event_type = event.get("type", "")
    if event_type == "error":
        message = str(event.get("message") or "")
    elif event_type == "turn.failed":
        error = event.get("error")
        if isinstance(error, dict):
            error = error.get("message")
        message = str(error or event.get("message") or "")
    elif event_type == "item.completed":
        item = event.get("item") or {}
        message = str(item.get("message") or "") if item.get("type") == "error" else ""
    else:
        message = ""
    if not message:
        return None
    lower = message.lower()
    if "defaulting to fallback metadata" in lower:
        return None
    if "under-development features enabled" in lower:
        return None  # warning about a feature this config enables on purpose
    if "does not exist or you do not have access" in lower:
        return message
    if "invalid api key" in lower or "incorrect api key" in lower:
        return message
    # Match HTTP statuses only as statuses: messages also carry paths and ids
    # (e.g. a workspace named after the time 11:40:15 contains "401").
    status = _HTTP_STATUS.search(lower)
    code = int(status.group(1) or status.group(2)) if status else None
    if code == 404 and "not found" in lower and "model" in lower:
        return message
    if code == 401 or "401 unauthorized" in lower:
        return message
    if code == 403 and ("forbidden" in lower or "access" in lower):
        return message
    return None


def _is_productive_codex_event(event: dict) -> bool:
    """Return True when a JSONL event indicates real agent work, not a reconnect."""
    event_type = event.get("type", "")
    if event_type in {"thread.started", "turn.completed"}:
        return True
    if event_type == "item.completed":
        return (event.get("item") or {}).get("type") not in {"error"}
    if event_type == "item.started":
        return (event.get("item") or {}).get("type") in {
            "mcp_tool_call",
            "command_execution",
            "agent_message",
        }
    return False


def _reconnect_transport_failed(event: dict) -> bool:
    """Return True when Codex exhausted reconnect attempts or fell back transport."""
    if event.get("type") == "error":
        return "Reconnecting... 5/5" in event.get("message", "")
    if event.get("type") == "item.completed":
        item = event.get("item") or {}
        if item.get("type") == "error":
            message = item.get("message", "")
            return "Falling back" in message or "timed out" in message.lower()
    return False


@dataclass(eq=False)
class CodexWorker(ResponseWorker):
    model: str | None = "gpt-5.4-mini"
    stall_timeout: int = DEFAULT_STALL_TIMEOUT_S
    workspace_name = "codex_workspace"

    def __post_init__(self) -> None:
        super().__post_init__()
        validate_reasoning_effort(self.reasoning_effort)
        self._host_model_budget = host_enforces_model_budget()
        self._codex_home = self.workspace / ".codex_home"

    def _reset_stream(self) -> None:
        super()._reset_stream()
        self._responses = _ResponseBoundary()

    def _setup_workspace(self) -> None:
        prepare_workspace(self.workspace, self._codex_home)
        write_mcp_config(
            self._codex_home, self.mcp_servers(), self.llm_provider, cli=True
        )

    async def run(self, prompt: str) -> str:
        """Execute ``codex exec`` and return the final assistant message.

        Returns an ``"ERROR: ..."`` string on subprocess failure, fatal API
        error, stall, or timeout.  The two-phase agent treats diagnosis
        ``ERROR:`` results as hard failures and skips submission.
        """
        self._setup_workspace()

        output_file = self.workspace / f"{self.phase}_output.txt"
        output_file.unlink(missing_ok=True)
        self._reset_stream()
        env = codex_env(codex_home=self._codex_home)

        cmd = ["codex", "exec"]
        provider_id = model_provider_id(self.llm_provider)
        if provider_id and provider_base_url(self.llm_provider):
            cmd += ["-c", f"model_provider={provider_id}"]
        if self.reasoning_effort is not None:
            cmd += ["-c", f"model_reasoning_effort={self.reasoning_effort}"]
        cmd += [
            "-m",
            self.model,
            "-C",
            str(self.workspace),
            "--sandbox",
            "workspace-write",
            "--skip-git-repo-check",
            "--output-last-message",
            str(output_file),
            "--json",
            prompt,
        ]

        self._log_command(cmd)
        try:
            returncode, stderr_text = await self._run_codex(cmd, env)
        except MaxStepsReached:
            return self._step_limit_report()
        except CodexFatalError as exc:
            self._logger.log(
                "subprocess_fatal",
                {"phase": self.phase, "error": str(exc)},
            )
            return f"ERROR: {self.phase} phase {exc}"
        except CodexSubprocessStallError as exc:
            self._logger.log(
                "subprocess_stall",
                {
                    "phase": self.phase,
                    "stall_s": exc.stall_s,
                    "reconnect_failure": exc.reconnect_failure,
                },
            )
            return f"ERROR: {self.phase} phase {exc}"
        except FileNotFoundError:
            return self._missing_cli("codex")

        self._flush_response()
        return self._report_exit(
            returncode,
            stderr_text,
            self._resolved_phase_output(output_file),
            empty_error="output file not created",
        )

    def _resolved_phase_output(self, output_file: Path) -> str:
        """Prefer Codex ``--output-last-message``, else last streamed agent_message."""
        try:
            text = output_file.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        return text or self._last_assistant_text

    async def _run_codex(self, cmd: list[str], env: dict[str, str]) -> tuple[int, str]:
        """Extend the watchdog only on productive events, including after reconnects."""
        loop = asyncio.get_running_loop()
        stall_at = loop.time() + self.stall_timeout
        reconnect_at = None
        timer = asyncio.timeout_at(stall_at)

        def handle_line(raw: str) -> None:
            nonlocal stall_at, reconnect_at
            now = loop.time()
            deadline = timer.when()
            if deadline is not None and now >= deadline:
                raise TimeoutError
            event = parse_stdout_event(raw, stream_output=self.stream_output)
            if event is None:
                return
            fatal = _fatal_codex_error_message(event)
            if fatal is not None:
                raise CodexFatalError(fatal)
            if _is_productive_codex_event(event):
                stall_at = now + self.stall_timeout
                reconnect_at = None
                timer.reschedule(stall_at)
            elif _reconnect_transport_failed(event) and reconnect_at is None:
                reconnect_at = now + RECONNECT_STALL_TIMEOUT_S
                timer.reschedule(min(stall_at, reconnect_at))
            self._log_codex_event(event)

        try:
            async with timer:
                return await run_cli(
                    cmd, env=env, cwd=self.workspace, handle_line=handle_line
                )
        except TimeoutError:
            deadline = timer.when()
            if not timer.expired() and (deadline is None or loop.time() < deadline):
                raise
            reconnect = reconnect_at is not None and reconnect_at <= stall_at
            raise CodexSubprocessStallError(
                stall_s=RECONNECT_STALL_TIMEOUT_S if reconnect else self.stall_timeout,
                reconnect_failure=reconnect,
            ) from None

    def _log_codex_event(self, event: dict) -> None:
        event_type = event.get("type", "codex_event")
        item = event.get("item") or {}
        item_type = item.get("type")

        if self._responses.observe(event):
            self._start_response(host_budget=self._host_model_budget)

        # Canonical tool_* for MCP and shell — avoid raw item.* tool mirrors.
        if item_type == "mcp_tool_call":
            self._log_mcp_tool_item(event_type, item)
        elif item_type == "command_execution":
            self._log_command_execution_item(event_type, item)
        elif event_type == "turn.completed":
            # The turn's usage covers every response of this ``codex exec`` run;
            # the last response carries it so steps and tokens both add up.
            self._flush_response(event.get("usage") or {})
        elif event_type == "turn.started":
            pass  # Each response gets its own llm_start / llm_end pair.
        else:
            self._logger.log(event_type, {"codex_event": event})
            if event_type == "item.completed" and item_type == "agent_message":
                text = str(item.get("text") or "").strip()
                if text:
                    self._last_assistant_text = text
                    self._response_text.append(text)
            elif event_type == "item.completed" and item_type == "reasoning":
                text = str(item.get("text") or "").strip()
                if text:
                    self._response_reasoning.append(text)

    def _log_mcp_tool_item(self, event_type: str, item: dict) -> None:
        tool = str(item.get("tool", ""))
        item_id = item.get("id")
        arguments = item.get("arguments")
        if event_type == "item.started":
            self._start_tool(tool, item_id, arguments)
            return
        if event_type != "item.completed":
            return
        if item.get("error") is not None:
            self._logger.log(
                "tool_error",
                self._resolve_tool(tool, item_id, arguments, output=str(item["error"])),
            )
            return
        result = item.get("result")
        if isinstance(result, dict):
            content = result.get("content")
            if isinstance(content, list):
                output = "\n".join(
                    str(block.get("text", ""))
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                )
            else:
                output = json.dumps(result, ensure_ascii=False)
        else:
            output = str(result or "")
        self._finish_tool(tool, item_id, arguments, output)

    def _log_command_execution_item(self, event_type: str, item: dict) -> None:
        item_id = item.get("id")
        command = item.get("command")
        tool_input = {"command": command} if command is not None else None
        if event_type == "item.started":
            self._start_tool("bash", item_id, tool_input)
            return
        if event_type != "item.completed":
            return
        output = item.get("aggregated_output")
        if output is None:
            output = ""
        exit_code = item.get("exit_code")
        failed = item.get("status") == "failed" or (
            exit_code is not None and exit_code != 0
        )
        self._finish_tool(
            "bash",
            item_id,
            tool_input,
            str(output),
            error=f"exit_code={exit_code}" if failed else None,
        )
