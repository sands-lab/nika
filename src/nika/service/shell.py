"""Shared shell resolution and command wrapping for container exec."""

from __future__ import annotations

import shlex
import uuid
from typing import Literal, Protocol

SHELL_PROBE_CMD = (
    "/bin/sh -c 'if [ -x /bin/bash ]; then echo /bin/bash; "
    "elif [ -x /bin/sh ]; then echo /bin/sh; else echo /bin/sh; fi'"
)


def escape_for_shell_c(command: str) -> str:
    # Only single quotes need escaping inside '...'; backslashes there are
    # literal, so escaping double quotes would split quoted arguments.
    return command.replace("'", "'\\''")


def router_cli_argument(command: str) -> str:
    """Escape a router CLI command for the single-quoted slot of its wrapper.

    The command reaches the router's CLI as one argument, so quotes or shell
    operators in it cannot start another program in the container.
    """
    if "\n" in command or "\r" in command:
        raise ValueError("Run one router CLI command per call, without newlines.")
    return escape_for_shell_c(command)


def program_arguments(args: str) -> str:
    """Quote each word of *args*, so they reach the program as arguments only."""
    return shlex.join(shlex.split(args))


IPERF_MAX_DURATION_SEC = 300
CURL_MAX_TIMES = 100

_FORBIDDEN_IPERF_LONG_FLAGS = frozenset(
    {
        "--pidfile",
        "--logfile",
        "--file",
        "--client",
        "--server",
        "--daemon",
        "--rsa-public-key-path",
        "--rsa-private-key-path",
        "--authorized-users-path",
    }
)
_FORBIDDEN_IPERF_SHORT_FLAGS = frozenset({"I", "F", "c", "s", "D"})
_IPERF_SHORT_VALUE_FLAGS = frozenset(
    {
        "p",
        "f",
        "i",
        "A",
        "B",
        "T",
        "t",
        "n",
        "k",
        "l",
        "b",
        "P",
        "w",
        "C",
        "M",
        "S",
        "L",
        "O",
        "c",
        "F",
        "I",
    }
)


def iperf_arguments(args: str, *, role: Literal["server", "client"]) -> str:
    """Validate and quote caller-supplied ``iperf3`` arguments.

    Forbids flags that read or write files, daemonize, override the pidfile, or
    override the client/server role.
    """
    tokens = shlex.split(args)
    after_double_dash = False
    for token in tokens:
        if after_double_dash:
            continue
        if token == "--":
            after_double_dash = True
            continue
        if token.startswith("--"):
            flag = token.split("=", 1)[0]
            if flag in _FORBIDDEN_IPERF_LONG_FLAGS:
                raise ValueError(f"iperf3 {role} option {flag!r} is not allowed.")
        elif token.startswith("-") and len(token) > 1:
            for ch in token[1:]:
                if ch in _FORBIDDEN_IPERF_SHORT_FLAGS:
                    raise ValueError(f"iperf3 {role} option -{ch} is not allowed.")
                if ch in _IPERF_SHORT_VALUE_FLAGS:
                    break
    return shlex.join(tokens)


def validate_iperf_duration(duration: int) -> int:
    if (
        isinstance(duration, bool)
        or not isinstance(duration, int)
        or not (1 <= duration <= IPERF_MAX_DURATION_SEC)
    ):
        raise ValueError(
            f"duration must be an integer between 1 and {IPERF_MAX_DURATION_SEC} seconds."
        )
    return duration


def validate_curl_times(times: int) -> int:
    if (
        isinstance(times, bool)
        or not isinstance(times, int)
        or not (1 <= times <= CURL_MAX_TIMES)
    ):
        raise ValueError(f"times must be an integer between 1 and {CURL_MAX_TIMES}.")
    return times


def wrap_shell_command(shell: str, command: str) -> str:
    escaped = escape_for_shell_c(command)
    return f"{shell} -c '{escaped}'"


def ping_exec_timeout(count: int) -> float:
    """Exec budget for ``ping -c count``: ~1 s per probe plus iputils' ~10 s
    linger when no reply arrives, so loss reads as loss, not a timeout."""
    return float(max(int(count), 1)) + 12.0


def curl_web_test_command(url: str) -> str:
    """One timed HTTP fetch the way a normal client does it.

    Sends ``Accept-Encoding`` (``--compressed``) and reports the HTTP status and
    downloaded bytes alongside the timings, so a slow, empty, or non-200
    response is distinguishable from a transport failure.
    """
    return (
        "curl --compressed --connect-timeout 5 --max-time 10 "
        "-w 'namelookup:%{time_namelookup}, "
        "connect:%{time_connect}, "
        "appconnect:%{time_appconnect}, "
        "pretransfer:%{time_pretransfer}, "
        "starttransfer:%{time_starttransfer}, "
        "total:%{time_total}, "
        "http_code:%{http_code}, "
        "size_download:%{size_download}\\n' "
        f"-o /dev/null -s -- {shlex.quote(url)}"
    )


def iperf_server_commands(server_args: str = "") -> tuple[str, str]:
    """Return ``(start, stop)`` shell commands for a one-off iperf3 daemon.

    The daemon records its PID so ``stop`` kills only this server, never
    iperf3 processes that scenario traffic generators run in the background.
    """
    pidfile = f"/tmp/iperf3-{uuid.uuid4().hex[:12]}.pid"
    start = (
        f"iperf3 -s -D -I {pidfile} {iperf_arguments(server_args, role='server')}"
    ).rstrip()
    stop = (
        f'[ -s {pidfile} ] && kill "$(cat {pidfile})" 2>/dev/null; '
        f"rm -f {pidfile}; true"
    )
    return start, stop


class ExecFn(Protocol):
    def __call__(self, node: str, cmd: str, *, timeout: float = 10.0) -> str: ...


class ShellResolver:
    """Cache per-node shell paths discovered via exec or lab metadata."""

    def __init__(self) -> None:
        self._cache: dict[str, str] = {}

    def resolve(
        self,
        node: str,
        exec_fn: ExecFn,
        *,
        preferred_shell: str | None = None,
    ) -> str:
        cached = self._cache.get(node)
        if cached is not None:
            return cached
        if preferred_shell is not None:
            self._cache[node] = preferred_shell
            return preferred_shell
        probed = exec_fn(node, SHELL_PROBE_CMD).strip()
        shell = probed if probed in ("/bin/bash", "/bin/sh") else "/bin/sh"
        self._cache[node] = shell
        return shell

    def exec_via_shell(
        self,
        node: str,
        command: str,
        exec_fn: ExecFn,
        *,
        preferred_shell: str | None = None,
        timeout: float = 10.0,
    ) -> str:
        shell = self.resolve(node, exec_fn, preferred_shell=preferred_shell)
        wrapped = wrap_shell_command(shell, command)
        return exec_fn(node, wrapped, timeout=timeout)
