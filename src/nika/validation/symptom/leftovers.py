"""Remove what symptom checks leave in a lab before an agent enters it.

Some checks keep a helper running from the healthy baseline to the reading
after injection. Its process and files mark the node the check is about.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from nika.utils.parallel import bounded_parallel_map

if TYPE_CHECKING:
    from nika.runtime.base import LabRuntime

# Starts a background helper that ``remove_probe_leftovers`` can find.
# Files it needs on a node are named /tmp/probe-*.
HELPER = "PROBE_HELPER=1 nohup"

# A fault that limits a node's CPU makes these few commands take over a minute.
_REMOVE_TIMEOUT_SEC = 180

_REMOVE = (
    "for env in /proc/[0-9]*/environ; do "
    '[ -e "$env" ] || continue; '
    "if grep -qs 'PROBE_HELPER=1' \"$env\"; then "
    "pid=${env#/proc/}; kill -9 ${pid%/environ} 2>/dev/null; fi; done; "
    "rm -f /tmp/probe-*; "
    # A killed process stays listed until the kernel has torn it down.
    "for try in 1 2 3 4 5; do "
    "files_left=0; "
    'for f in /tmp/probe-*; do if [ -e "$f" ] || [ -L "$f" ]; then files_left=1; break; fi; done; '
    "alive=0; scanned=0; "
    "for env in /proc/[0-9]*/environ; do "
    '[ -e "$env" ] || continue; '
    "grep -qs 'PROBE_HELPER=1' \"$env\"; rc=$?; "
    'if [ "$rc" -eq 0 ]; then alive=1; break; '
    'elif [ "$rc" -eq 1 ]; then scanned=1; fi; done; '
    'if [ "$files_left" -eq 0 ] && [ "$alive" -eq 0 ] && [ "$scanned" -eq 1 ]; '
    "then echo CLEAN; break; fi; "
    "sleep 1; done"
)


def remove_probe_leftovers(runtime: LabRuntime) -> list[str]:
    """Stop probe helpers and delete their files; return nodes not confirmed clean."""
    nodes = runtime.list_nodes()
    outputs = bounded_parallel_map(
        lambda node: runtime.exec(node, _REMOVE, timeout=_REMOVE_TIMEOUT_SEC), nodes
    )
    return [
        node
        for node, output in zip(nodes, outputs, strict=True)
        if "CLEAN" not in output.split()
    ]
