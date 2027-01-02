"""Low-level execution and config-file helpers shared across router platforms."""

from __future__ import annotations

import shlex
from collections.abc import Callable, Iterable
from typing import Any

from nika.utils.parallel import bounded_parallel_map


def checked_exec(runtime: Any, node: str, command: str) -> str:
    """Run a command and reject nonzero exits reported as ordinary output."""
    marker = "NIKA_RECOVERY_COMMAND_OK"
    output = runtime.exec(node, f"({command}) && printf '\\n{marker}\\n'")
    lines = output.rstrip().splitlines()
    if marker not in lines:
        raise RuntimeError(f"Recovery command failed on {node}")
    return "\n".join(line for line in lines if line != marker).removesuffix("\n")


def rewrite_saved_config_files(
    exec_cmd: Callable[[str, str], Any],
    nodes: Iterable[str],
    directory: str,
    pattern: str,
    timestamp: float,
) -> None:
    """Recreate a platform's saved files on every peer, then align modification times."""
    command = (
        f"set -e; directory={shlex.quote(directory)}; pattern={shlex.quote(pattern)}; "
        'for f in "$directory"/$pattern; do [ -f "$f" ] || continue; '
        'cp -p "$f" "$f.new"; mv -f "$f.new" "$f"; done; '
        f'touch -c -d @{int(timestamp)} "$directory" "$directory"/$pattern'
    )
    bounded_parallel_map(lambda node: exec_cmd(node, command), list(nodes))
