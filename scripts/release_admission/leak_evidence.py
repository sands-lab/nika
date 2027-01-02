"""Leak-scan findings that compare whole snapshots across nodes and phases."""

from __future__ import annotations

from decimal import Decimal
from typing import Any


def prefault_mentions(state: dict[str, dict[str, Any] | None]) -> list[str]:
    """Agent-visible ``nika`` mentions that were there before inject."""
    found: list[str] = []
    for node, snap in sorted(state.items()):
        if not snap:
            continue
        paths = [p for p in snap.get("files", {}) if "nika" in p.lower()]
        found += [
            f"{node}:{path}" for path in sorted({*paths, *snap.get("nika_files", [])})
        ]
        for section, lines in sorted(snap["text"].items()):
            found += [
                f"{node}:{section}: {line[:160]}"
                for line in dict.fromkeys(lines)
                if "nika" in line
            ]
    return found


def file_time_asymmetries(before, after, machines) -> list[dict[str, Any]]:
    """Find refreshed file times with unchanged same-role/platform peers."""
    findings = []
    for node, identity in sorted(machines.items()):
        if identity is None or getattr(identity, "role", None) is None:
            continue
        peers = [
            other
            for other, peer in machines.items()
            if other != node
            and peer is not None
            and getattr(peer, "role", None) == identity.role
            and getattr(peer, "service_type", None)
            == getattr(identity, "service_type", None)
            and set(peer.capabilities) == set(identity.capabilities)
        ]
        old = (before.get(node) or {}).get("file_times", {})
        new = (after.get(node) or {}).get("file_times", {})
        for path in sorted(old.keys() & new.keys()):
            fields = {}
            for field in ("mtime", "ctime"):
                previous, current = old[path][field], new[path][field]
                if Decimal(current) <= Decimal(previous):
                    continue
                unchanged = {}
                for peer in sorted(peers):
                    peer_old = (before.get(peer) or {}).get("file_times", {}).get(path)
                    peer_new = (after.get(peer) or {}).get("file_times", {}).get(path)
                    if (
                        peer_old
                        and peer_new
                        and Decimal(peer_old[field]) == Decimal(peer_new[field])
                        and Decimal(peer_new[field]) < Decimal(current)
                    ):
                        unchanged[peer] = peer_new[field]
                if unchanged:
                    fields[field] = {
                        "before": previous,
                        "after": current,
                        "unchanged_peers": unchanged,
                    }
            if fields:
                findings.append({"node": node, "path": path, "times": fields})
    return findings


_ELEVATED_SH = (
    'if command -v nice >/dev/null 2>&1; then exec nice -n -20 /bin/sh -c "$1"; '
    'else exec /bin/sh -c "$1"; fi'
)


def privileged_exec(runtime: Any, node: str, command: str, timeout: float) -> str:
    """Run a host-only inspection script above nice-0 competing workloads.

    CPU-contention faults restrict a container's CFS quota while spawning many
    nice-0 workers. Granting ``privileged=True`` to this transient ``exec`` lets
    ``nice -n -20`` preempt those workers inside the existing cgroup without
    altering container limits, running processes, or post-exec state.
    """
    from nika.runtime.containerlab.runtime import ContainerlabRuntime
    from nika.runtime.kathara.runtime import KatharaRuntime

    if not isinstance(runtime, (KatharaRuntime, ContainerlabRuntime)):
        return runtime.exec(node, command, timeout=timeout)
    from nika.runtime.shared.containers import isolated_container_pid
    from nika.runtime.shared.execution import (
        exec_with_timeout,
        merge_exec_output,
        without_shell_history,
    )

    shell_cmd = without_shell_history(command)

    def _run() -> str:
        container = runtime.get_container(node)
        isolated_container_pid(container)
        _, (stdout, stderr) = container.exec_run(
            ["/bin/sh", "-c", _ELEVATED_SH, "sh", shell_cmd],
            privileged=True,
            demux=True,
        )
        return merge_exec_output(stdout, stderr)

    return exec_with_timeout(_run, timeout=timeout, node=node, cmd=command)
