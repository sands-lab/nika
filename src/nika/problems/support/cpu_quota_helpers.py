"""Helpers for Docker/cgroup CPU quota injection and recovery."""

from __future__ import annotations

import hashlib
import re
from typing import TYPE_CHECKING, Any

from nika.utils.logger import system_logger

if TYPE_CHECKING:
    from nika.runtime.base import LabRuntime

NANOCPUS_PER_CPU = 1_000_000_000
DEFAULT_CPU_PERIOD_US = 100_000


def cpu_quota_to_nano_cpus(cpu_quota: float) -> int:
    """Convert a fractional CPU quota (e.g. 0.25) to Docker NanoCpus."""
    if cpu_quota <= 0:
        raise ValueError(f"cpu_quota must be positive, got {cpu_quota}")
    return int(round(cpu_quota * NANOCPUS_PER_CPU))


def nano_cpus_to_cfs(nano_cpus: int) -> tuple[int, int]:
    """Return (cpu_period, cpu_quota) for CFS when NanoCPUs is unavailable.

    ``nano_cpus == 0`` means unlimited (cpu_quota=-1).
    """
    if nano_cpus < 0:
        raise ValueError(f"nano_cpus must be >= 0, got {nano_cpus}")
    if nano_cpus == 0:
        return DEFAULT_CPU_PERIOD_US, -1
    quota = max(1000, int(round(nano_cpus * DEFAULT_CPU_PERIOD_US / NANOCPUS_PER_CPU)))
    return DEFAULT_CPU_PERIOD_US, quota


def read_nano_cpus(runtime: "LabRuntime", host: str) -> int:
    """Return the container's effective NanoCpus (0 means unlimited)."""
    container = runtime.get_container(host)
    container.reload()
    host_config = container.attrs.get("HostConfig") or {}
    nano = host_config.get("NanoCpus")
    if nano is not None and int(nano) != 0:
        return int(nano)
    period = int(host_config.get("CpuPeriod") or 0)
    quota = int(host_config.get("CpuQuota") or 0)
    if period > 0 and quota > 0:
        return int(round(quota / period * NANOCPUS_PER_CPU))
    return 0


def container_commands(runtime: "LabRuntime", host: str) -> list[str]:
    """Return the container's process command lines as seen from the host.

    ``docker top`` needs no CPU inside the container, so it stays reliable
    while a tight quota starves ``docker exec`` there.
    """
    top = runtime.get_container(host).top()
    column = top["Titles"].index("CMD")
    return [row[column] for row in top.get("Processes") or []]


def _update_container_resources(container: Any, data: dict[str, Any]) -> None:
    """POST /containers/{id}/update with a raw resource body.

    docker-py 7.x ``Container.update()`` omits NanoCPUs, but Kathara creates
    containers with NanoCPUs set, and Docker rejects CpuPeriod/CpuQuota updates
    in that state. The Engine API still accepts NanoCPUs directly.
    """
    api = container.client.api
    url = api._url("/containers/{0}/update", container.id)
    resp = api._post_json(url, data=data)
    api._raise_for_status(resp)


def set_nano_cpus(runtime: "LabRuntime", host: str, nano_cpus: int) -> None:
    """Apply a Docker NanoCpus limit (0 restores unlimited)."""
    if nano_cpus < 0:
        raise ValueError(f"nano_cpus must be >= 0, got {nano_cpus}")
    container = runtime.get_container(host)
    container.reload()
    host_config = container.attrs.get("HostConfig") or {}
    has_nano = int(host_config.get("NanoCpus") or 0) != 0

    if nano_cpus == 0:
        # Cannot mix NanoCPUs with CpuPeriod/CpuQuota in one update. Clear
        # NanoCPUs alone; Docker treats 0 as unlimited for that field.
        if has_nano:
            _update_container_resources(container, {"NanoCPUs": 0})
            container.reload()
            host_config = container.attrs.get("HostConfig") or {}
            has_nano = int(host_config.get("NanoCpus") or 0) != 0
        if not has_nano:
            period, quota = nano_cpus_to_cfs(0)
            try:
                container.update(cpu_period=period, cpu_quota=quota)
            except Exception:
                # Some runtimes already have no CFS quota; ignore.
                pass
        return

    if has_nano:
        # Preserve Kathara's create-time NanoCPUs domain. Use CFS for an
        # unlimited container so CpuQuota=-1 can restore its original state;
        # Docker treats a NanoCPUs=0 update as an unchanged limit.
        _update_container_resources(container, {"NanoCPUs": int(nano_cpus)})
        return

    period, quota = nano_cpus_to_cfs(nano_cpus)
    container.update(cpu_period=period, cpu_quota=quota)


def expand_cpu_list(spec: str) -> list[int]:
    """Expand a Linux CPU list string (e.g. ``'0-3,8-11'``) into sorted CPU IDs."""
    cpus: list[int] = []
    for part in spec.strip().split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start_s, end_s = part.split("-", 1)
            start, end = int(start_s), int(end_s)
            if start > end:
                raise ValueError(f"Invalid CPU range {part!r} in {spec!r}")
            cpus.extend(range(start, end + 1))
        else:
            cpus.append(int(part))
    return sorted(set(cpus))


def pin_single_cpu(runtime: Any, host: str, *, seed: str = "") -> str | None:
    """Pin ``host`` to one deterministic CPU from its allowed list.

    Spreads concurrent labs across available cores using ``seed:host`` and
    falls back cleanly when the host runtime lacks cgroup ``cpuset``
    delegation. Returns the previous ``Cpus_allowed_list`` when changed, else
    ``None``.
    """
    get_container = getattr(runtime, "get_container", None)
    if get_container is None:
        return None
    try:
        status = runtime.exec(host, "cat /proc/1/status", timeout=15)
    except Exception as exc:  # noqa: BLE001 - best-effort affinity pinning
        system_logger.warning(
            "Failed to read CPU affinity for %s (%s); leaving cpuset unchanged",
            host,
            exc,
        )
        return None
    match = re.search(r"^Cpus_allowed_list:\s*(\S+)", status, re.MULTILINE)
    if not match:
        return None
    allowed = match.group(1)
    try:
        cpus = expand_cpu_list(allowed)
    except ValueError:
        return None
    if len(cpus) <= 1:
        return None
    index = int(hashlib.sha256(f"{seed}:{host}".encode()).hexdigest(), 16) % len(cpus)
    cpu = cpus[index]
    try:
        get_container(host).update(cpuset_cpus=str(cpu))
    except Exception as exc:  # noqa: BLE001 - hosts without cpuset delegation
        system_logger.warning(
            "Failed to pin %s to CPU %d (%s); leaving cpuset unchanged",
            host,
            cpu,
            exc,
        )
        return None
    return allowed
