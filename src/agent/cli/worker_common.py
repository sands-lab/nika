"""Worker settings, phase-scoped tools and subprocess streaming."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import suppress
from dataclasses import KW_ONLY, dataclass
from pathlib import Path
from typing import Any, ClassVar

from agent.base import max_steps_report
from agent.protocols import PHASES
from agent.runtime.contract import normalize_usage
from agent.utils.loggers import (
    MessageLogger,
    PendingToolCallTracker,
    tool_event_payload,
)
from agent.utils.mcp_client import session_mcp_config


@dataclass(eq=False)
class PhaseWorker(ABC):
    """One CLI invocation or SDK session. Never share state between phases."""

    session_id: str
    session_dir: str | Path
    phase: str
    model: str | None = None
    max_steps: int = 20
    _: KW_ONLY
    llm_provider: str
    stream_output: bool = True
    trace_dir: str | None = None
    max_tokens: int | None = None
    reasoning_effort: str | None = None
    system_prompt: str | None = None

    workspace_name: ClassVar[str | None] = None
    separate_system_prompt: ClassVar[bool] = False
    model_label: ClassVar[str | None] = None

    @classmethod
    def resolve_model(cls, model: str | None) -> str | None:
        if cls.model_label is None:
            return model
        if not model or not model.strip():
            raise ValueError(f"The run has no {cls.model_label} model.")
        return model.strip()

    def __post_init__(self) -> None:
        if self.phase not in PHASES:
            raise ValueError(f"phase must be one of {PHASES}, got {self.phase!r}")
        self.model = self.resolve_model(self.model)
        self.session_dir = Path(self.session_dir)
        if self.workspace_name is not None:
            self.workspace = self.session_dir / self.workspace_name
        self._logger = MessageLogger(
            phase=self.phase, session_dir=str(self.trace_dir or self.session_dir)
        )

    def required_model(self) -> str:
        if self.model is None:
            raise ValueError(f"The run has no {self.model_label} model.")
        return self.model

    def mcp_servers(self) -> dict:
        servers = session_mcp_config(self.phase)
        self._logger.log("mcp_config", {"phase": self.phase, "servers": list(servers)})
        return servers

    @abstractmethod
    async def run(self, prompt: str) -> str: ...


class MaxStepsReached(Exception):
    """The CLI started another model response after exhausting its budget."""


_STDERR_LIMIT = 256 * 1024


async def _stderr_tail(reader: asyncio.StreamReader) -> bytes:
    """Drain continuously so a noisy child cannot block on its stderr pipe."""
    tail = bytearray()
    truncated = False
    while chunk := await reader.read(64 * 1024):
        tail.extend(chunk)
        if len(tail) > _STDERR_LIMIT:
            truncated = True
            del tail[:-_STDERR_LIMIT]
    if truncated:
        marker = b"[stderr truncated]\n"
        tail[: len(marker)] = marker
    return bytes(tail)


async def run_cli(
    cmd: list[str],
    *,
    env: dict[str, str],
    cwd: Path,
    handle_line: Callable[[str], None],
) -> tuple[int, str]:
    """Stream a CLI's events, reaping its process group on any interrupted exit."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        env=env,
        cwd=str(cwd),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=8 * 1024 * 1024,
        start_new_session=os.name == "posix",
    )
    assert proc.stdout is not None and proc.stderr is not None
    stderr = asyncio.create_task(_stderr_tail(proc.stderr))
    try:
        while line := await proc.stdout.readline():
            handle_line(line.decode("utf-8", errors="replace").rstrip("\n"))
        return await proc.wait(), (await asyncio.shield(stderr)).decode(
            "utf-8", errors="replace"
        )
    except BaseException:
        # Helpers can hold the pipes open even after the CLI itself exited.
        with suppress(ProcessLookupError):
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            elif proc.returncode is None:
                proc.kill()
        # Drain paused pipes so Process.wait() can finish. A detached helper
        # may still own the write ends. Close only our readers in that case.
        drained = asyncio.gather(
            _stderr_tail(proc.stdout), stderr, proc.wait(), return_exceptions=True
        )
        try:
            await asyncio.wait({drained}, timeout=0.25)
        finally:
            if not drained.done():
                # asyncio.Process exposes no public way to close its read pipes.
                transport = getattr(proc, "_transport")  # noqa: B009
                for fd in (1, 2):
                    pipe = transport.get_pipe_transport(fd)
                    if pipe is not None:
                        pipe.close()
                await drained
        raise


def parse_stdout_event(raw: str, *, stream_output: bool) -> dict | None:
    """Decode a JSON event, optionally showing plain-text messages."""
    raw = raw.strip()
    if not raw:
        return None
    try:
        event = json.loads(raw)
    except json.JSONDecodeError:
        if stream_output:
            print(raw, flush=True)
        return None
    return event if isinstance(event, dict) else None


class ResponseWorker(PhaseWorker):
    """Translate one CLI run into phase, model response and tool events."""

    def __post_init__(self) -> None:
        super().__post_init__()
        self._reset_stream()

    def _reset_stream(self) -> None:
        self._response_count = 0
        self._last_assistant_text = ""
        self._pending_tool_calls = PendingToolCallTracker()
        self._response_open = False
        self._response_text: list[str] = []
        self._response_reasoning: list[str] = []

    def _start_response(self, *, host_budget: bool = False) -> None:
        self._flush_response()
        self._response_count += 1
        if not host_budget and self._response_count > self.max_steps:
            raise MaxStepsReached()
        self._response_open = True
        self._logger.log(
            "llm_start",
            {"model": {"name": self.model}, "response": self._response_count},
        )

    def _flush_response(self, usage: Any | None = None) -> str:
        """Log the open model response and return its text."""
        if not self._response_open:
            return ""
        text = "\n".join(self._response_text)
        payload: dict[str, Any] = {
            "text": text,
            "usage_metadata": normalize_usage(usage) if usage is not None else {},
        }
        if self._response_reasoning:
            payload["reasoning_content"] = "\n\n".join(self._response_reasoning)
        self._logger.log("llm_end", payload)
        self._response_open = False
        self._response_text = []
        self._response_reasoning = []
        return text

    def _start_tool(self, name: str, call_id: str | None, arguments: Any) -> None:
        self._logger.log(
            "tool_start",
            self._pending_tool_calls.register(
                name=name, tool_call_id=call_id, input=arguments
            ),
        )

    def _resolve_tool(
        self, name: str, call_id: str | None, arguments: Any, output: Any
    ) -> dict[str, Any]:
        call = self._pending_tool_calls.resolve(
            name=name, tool_call_id=call_id, input=arguments
        )
        return tool_event_payload(
            name=name or call.get("name") or None,
            input=call.get("input") or arguments,
            tool_call_id=call_id,
            output=output,
        )

    def _finish_tool(
        self,
        name: str,
        call_id: str | None,
        arguments: Any,
        output: Any,
        *,
        error: str | None = None,
    ) -> None:
        payload = self._resolve_tool(name, call_id, arguments, output)
        payload["output_type"] = "tool_result"
        if error is None:
            self._logger.log("tool_end", payload)
        else:
            self._logger.log("tool_error", {**payload, "error": error})

    def _log_command(self, cmd: list[str]) -> None:
        # These CLIs take the prompt last. Keep it out of the command preview.
        self._logger.log("prompt", {"text": cmd[-1]})
        self._logger.log(
            "subprocess_start",
            {
                "command": " ".join(cmd[:-1][:6] + ["..."]),
                "phase": self.phase,
            },
        )

    def _missing_cli(self, name: str) -> str:
        self._logger.log("subprocess_error", {"error": f"{name} not found in PATH"})
        return f"ERROR: '{name}' not found in PATH"

    def _step_limit_report(self) -> str:
        self._flush_response()
        return max_steps_report(
            self._logger,
            max_steps=self.max_steps,
            latest_text=self._last_assistant_text,
        )

    def _report_exit(
        self,
        returncode: int,
        stderr: str,
        result: str,
        *,
        empty_error: str,
        session_error: str = "",
        detail: str = "",
    ) -> str:
        """Recover captured text on failure, preserving the CLI error in the trace."""
        if result:
            payload: dict[str, Any] = {
                "phase": self.phase,
                "output_length": len(result),
            }
            if returncode or session_error:
                payload.update(returncode=returncode, stderr=stderr[:500])
                if session_error:
                    payload["error"] = session_error
                self._logger.log("subprocess_nonzero_recovered", payload)
            else:
                self._logger.log("subprocess_done", payload)
                return result
        elif session_error:
            self._logger.log(
                "subprocess_error", {"error": session_error, "stderr": stderr[:2000]}
            )
            return f"ERROR: {self.phase} phase {session_error}"
        elif returncode:
            self._logger.log(
                "subprocess_error", {"returncode": returncode, "stderr": stderr[:2000]}
            )
            result = (
                f"ERROR: {self.phase} phase exited with code {returncode}. "
                f"stderr: {detail or stderr[:400]}"
            )
        else:
            self._logger.log("subprocess_error", {"error": empty_error})
            return f"ERROR: {self.phase} phase produced no output"
        if self.stream_output and stderr.strip():
            print(stderr, file=sys.stderr, flush=True)
        return result
