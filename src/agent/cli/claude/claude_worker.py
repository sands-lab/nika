"""Run Claude Code with phase-specific MCP tools and record its streamed response."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from agent.base import max_steps_report
from agent.cli.claude.config import (
    claude_env,
    isolation_args,
    use_bare_claude_mode,
)
from agent.cli.worker_common import PhaseWorker, parse_stdout_event, run_cli
from agent.utils.mcp_client import mcp_startup_error
from agent.utils.reasoning_effort import map_anthropic_effort
from agent.utils.skills import prepare_claude_workspace, skills_enabled


def _build_mcp_json(servers: dict) -> str:
    """Serialise an MCP server dict (from MCPServerConfig) as JSON."""
    mcp_servers: dict = {}
    for name, srv in servers.items():
        if srv.get("transport") == "http":
            entry: dict = {
                "type": "http",
                "url": srv["url"],
            }
            if srv.get("headers"):
                entry["headers"] = srv["headers"]
        else:
            entry = {
                "type": "stdio",
                "command": srv["command"],
                "args": srv["args"],
            }
            if srv.get("env"):
                entry["env"] = srv["env"]
        mcp_servers[name] = entry
    return json.dumps({"mcpServers": mcp_servers}, indent=2)


class _McpStartupError(Exception):
    """The CLI could not connect to a required MCP server."""


class ClaudeWorker(PhaseWorker):
    model_label = "Claude"
    workspace_name = "claude_workspace"

    def __post_init__(self) -> None:
        super().__post_init__()
        self._mcp_config_path: Path | None = None
        self._required_mcp_servers: set[str] = set()
        self._mcp_initialized = False
        self._final_result = ""
        self._last_assistant_text = ""
        self._max_turns_reached = False

    # ------------------------------------------------------------------
    # Workspace + MCP config setup
    # ------------------------------------------------------------------

    def _setup_workspace(self) -> None:
        self.workspace.mkdir(parents=True, exist_ok=True)
        prepare_claude_workspace(self.workspace)
        servers = self.mcp_servers()
        self._required_mcp_servers = set(servers)
        self._mcp_initialized = False
        self._final_result = ""
        config_path = self.workspace / f"{self.phase}_mcp_config.json"
        config_path.write_text(_build_mcp_json(servers), encoding="utf-8")
        self._mcp_config_path = config_path

    # ------------------------------------------------------------------
    # Subprocess invocation
    # ------------------------------------------------------------------

    async def run(self, prompt: str) -> str:
        """Execute ``claude -p`` and return the final assistant message.

        Returns an ``"ERROR: ..."`` string on subprocess failure or timeout.
        The two-phase agent treats diagnosis ``ERROR:`` results as hard
        failures and skips submission.
        """
        self._setup_workspace()

        env = {**os.environ, **claude_env(max_tokens=self.max_tokens)}
        # API-key / token mode needs --bare so Claude uses env credentials
        # (including credential placeholders) instead of prompting for /login.
        # Subscription / OAuth mode must not use --bare.
        bare = use_bare_claude_mode()

        assert self._mcp_config_path is not None
        cmd = [
            "claude",
            "-p",
        ]
        if bare:
            cmd.append("--bare")
        cmd += [
            "--dangerously-skip-permissions",
            "--mcp-config",
            str(self._mcp_config_path),
            *isolation_args(),
            "--model",
            self.model,
            "--max-turns",
            str(self.max_steps),
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        effort = map_anthropic_effort(self.reasoning_effort)
        if effort is not None:
            cmd += ["--effort", effort]
        if skills_enabled():
            cmd += ["--setting-sources", "project"]
        cmd.append(prompt)

        self._logger.log("prompt", {"text": prompt})
        self._logger.log(
            "subprocess_start",
            {"command": " ".join(cmd[:6] + ["..."]), "phase": self.phase},
        )

        try:
            returncode, stderr_text = await run_cli(
                cmd, env=env, cwd=self.workspace, handle_line=self._handle_stdout_line
            )
            if (
                returncode == 0
                and self._required_mcp_servers
                and not self._mcp_initialized
            ):
                raise _McpStartupError(
                    "Claude did not report MCP initialization status"
                )
        except _McpStartupError as exc:
            self._logger.log("mcp_connection_error", {"error": str(exc)})
            return f"ERROR: {exc}"
        except FileNotFoundError:
            self._logger.log("subprocess_error", {"error": "claude not found in PATH"})
            return "ERROR: 'claude' not found in PATH"

        if self._max_turns_reached:
            return max_steps_report(
                self._logger,
                max_steps=self.max_steps,
                latest_text=self._last_assistant_text,
            )
        if returncode != 0:
            self._logger.log(
                "subprocess_error",
                {"returncode": returncode, "stderr": stderr_text[:2000]},
            )
            if self.stream_output and stderr_text.strip():
                print(stderr_text, file=sys.stderr, flush=True)
            return (
                f"ERROR: {self.phase} phase exited with code {returncode}. "
                f"stderr: {stderr_text[:400]}"
            )

        if self._final_result:
            self._logger.log(
                "subprocess_done",
                {"phase": self.phase, "output_length": len(self._final_result)},
            )
            return self._final_result

        self._logger.log("subprocess_error", {"error": "no result event captured"})
        return f"ERROR: {self.phase} phase produced no output"

    def _handle_stdout_line(self, raw: str) -> None:
        event = parse_stdout_event(raw, stream_output=self.stream_output)
        if event is None:
            return

        if not (
            event.get("type") == "system" and event.get("subtype") == "thinking_tokens"
        ):
            self._logger.log(
                event.get("type", "claude_event"),
                {"claude_event": event},
            )

        if event.get("type") == "system" and event.get("subtype") == "init":
            self._mcp_initialized = True
            error = mcp_startup_error(
                event.get("mcp_servers") or [], self._required_mcp_servers
            )
            if error:
                raise _McpStartupError(error)

        if event.get("type") == "assistant":
            content = event.get("message", {}).get("content") or []
            texts = [
                block.get("text", "")
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            if any(texts):
                self._last_assistant_text = "\n".join(t for t in texts if t)

        # The result event carries the final assistant response.
        if event.get("type") == "result":
            if event.get("subtype") == "error_max_turns":
                self._max_turns_reached = True
            elif not event.get("is_error") and event.get("result", "") is not None:
                self._final_result = event.get("result", "")
