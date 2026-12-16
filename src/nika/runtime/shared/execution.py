"""Timed command execution shared by lab runtime backends."""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

EXEC_TIMEOUT_MARKER = "[TIMEOUT]"
DEVICE_READ_TIMEOUT_MARKER = "NIKA_DEVICE_READ_TIMEOUT"
DEVICE_READ_TIMEOUT_MESSAGE = (
    f"{EXEC_TIMEOUT_MARKER} Device command exceeded its ten-second timeout"
)
_EXEC_TIMEOUT_OUTPUT = re.compile(
    rf"^[ \t]*{re.escape(EXEC_TIMEOUT_MARKER)} Command "
    r"(?:timed out\b|'[\s\S]*?' on '[^'\n]*' exceeded "
    r"\d+(?:\.\d+)?(?:e[+-]?\d+)?s\.[ \t\r]*$)",
    re.MULTILINE,
)


def is_timeout_output(output: str) -> bool:
    """Recognize a timeout message emitted by the runtime."""
    return bool(_EXEC_TIMEOUT_OUTPUT.search(output)) or any(
        line.strip() in {DEVICE_READ_TIMEOUT_MARKER, DEVICE_READ_TIMEOUT_MESSAGE}
        for line in output.splitlines()
    )


def without_shell_history(cmd: str) -> str:
    """Keep runtime commands out of node shell histories.

    vtysh records every ``-c`` command in ``~/.history_frr`` and bash or ash
    write ``~/.bash_history`` or ``~/.ash_history``; injection and verification
    commands left there would point at the faulty router. The variables only
    redirect history files and do not restrict which commands run.
    """
    return f"export VTYSH_HISTFILE=/dev/null HISTFILE=/dev/null; {cmd}"


_FAILURE_LOGS: list[list[dict[str, Any]]] = []
_FAILURE_LOCK = threading.Lock()


def note_exec_failure(node: str, cmd: str, error: str) -> None:
    """Record a command that timed out or raised for every open collector."""
    with _FAILURE_LOCK:
        for log in _FAILURE_LOGS:
            log.append({"node": node, "cmd": cmd[:300], "error": error[:300]})


@contextmanager
def collect_exec_failures() -> Iterator[list[dict[str, Any]]]:
    """Collect lab commands that timed out or raised while the block runs.

    Probes reduce command output to booleans, so a timed-out ``ping`` reads the
    same as an unreachable host. Callers that must tell them apart inspect the
    collected failures.
    """
    log: list[dict[str, Any]] = []
    with _FAILURE_LOCK:
        _FAILURE_LOGS.append(log)
    try:
        yield log
    finally:
        with _FAILURE_LOCK:
            _FAILURE_LOGS[:] = [entry for entry in _FAILURE_LOGS if entry is not log]


def exec_with_timeout(
    run: Callable[[], str],
    *,
    timeout: float,
    node: str,
    cmd: str,
) -> str:
    from func_timeout import FunctionTimedOut, func_timeout

    try:
        output = func_timeout(timeout, run)
        if not isinstance(output, str):
            raise RuntimeError(f"Missing command output from {node}")
        return output
    except FunctionTimedOut:
        note_exec_failure(node, cmd, f"timeout after {timeout}s")
        return f"{EXEC_TIMEOUT_MARKER} Command '{cmd}' on '{node}' exceeded {timeout}s."


def _as_text(value: Any) -> str:
    if value is None or isinstance(value, int):
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def merge_exec_output(stdout: Any, stderr: Any) -> str:
    """Return one exec's output the same way on every backend.

    stdout and stderr are each stripped and joined with a newline; either may
    be empty. No exit-code markers are added, so callers parse identical text
    on Kathara and Containerlab.
    """
    parts = (_as_text(stdout).strip(), _as_text(stderr).strip())
    return "\n".join(part for part in parts if part)
