"""Docker and kernel version inspection for the local host."""

from __future__ import annotations

import platform

from nika.engine_protocol import HostInfo
from nika.runtime.shared.containers import docker_client


def local_host_info() -> HostInfo:
    """Docker server and kernel versions of this machine.

    The Docker version is ``None`` when the daemon cannot be reached.
    """
    try:
        docker = str(docker_client().version().get("Version") or "") or None
    except Exception:  # noqa: BLE001 - provenance must not stop a run
        docker = None
    return HostInfo(docker=docker, kernel=platform.release() or None)
