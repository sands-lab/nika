"""Pin a lab container to one CPU so CPU-sensitive symptoms reproduce on any host."""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any, Protocol

logger = logging.getLogger(__name__)

_ALLOWED_LIST_RE = re.compile(r"^Cpus_allowed_list:\s*(\S+)", re.MULTILINE)


class _PinnableRuntime(Protocol):
    def exec(self, node: str, cmd: str, *, timeout: float = ...) -> str: ...

    def get_container(self, node: str) -> Any: ...


def expand_cpu_list(spec: str) -> list[int]:
    """Expand a Linux CPU list such as ``0-3,8-11`` into sorted, unique CPU IDs."""
    cpus: set[int] = set()
    for part in spec.strip().split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start_s, end_s = part.split("-", 1)
            start, end = int(start_s), int(end_s)
            if start > end:
                raise ValueError(f"Invalid CPU range {part!r} in {spec!r}")
            cpus.update(range(start, end + 1))
        else:
            cpus.add(int(part))
    return sorted(cpus)


def pin_single_cpu(
    runtime: _PinnableRuntime, host: str, *, seed: str = ""
) -> str | None:
    """Pin ``host`` to one CPU chosen deterministically from its allowed list.

    The CPU depends on ``seed`` and ``host``, so concurrent labs with different
    seeds spread over the available cores. Returns the previous
    ``Cpus_allowed_list`` when the pin was applied, so the caller can restore it,
    and ``None`` when the container already has one CPU or the host cannot
    change its cpuset (for example rootless Docker without cgroup ``cpuset``
    delegation).
    """
    try:
        status = runtime.exec(host, "cat /proc/1/status", timeout=15)
    except Exception as exc:  # noqa: BLE001 - affinity pinning is best effort
        logger.warning("Cannot read the CPU affinity of %s: %s", host, exc)
        return None
    match = _ALLOWED_LIST_RE.search(status)
    if not match:
        return None
    allowed = match.group(1)
    try:
        cpus = expand_cpu_list(allowed)
    except ValueError:
        return None
    if len(cpus) <= 1:
        return None
    digest = hashlib.sha256(f"{seed}:{host}".encode()).hexdigest()
    cpu = cpus[int(digest, 16) % len(cpus)]
    try:
        runtime.get_container(host).update(cpuset_cpus=str(cpu))
    except Exception as exc:  # noqa: BLE001 - hosts without cpuset delegation
        logger.warning("Cannot pin %s to CPU %d: %s", host, cpu, exc)
        return None
    return allowed
