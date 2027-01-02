"""Host provenance for environments deployed locally or via NIKA Remote."""

from __future__ import annotations

from nika.engine_protocol import HostInfo
from nika.runtime.shared.host_info import local_host_info


def engine_host_info() -> HostInfo:
    """Host of the environments this NIKA deploys: NIKA Remote's, or this machine's."""
    from nika.remote.config import is_remote_enabled

    if not is_remote_enabled():
        return local_host_info()
    from nika.remote.client import RemoteClient

    try:
        health = RemoteClient().health()
    except Exception:  # noqa: BLE001 - provenance must not stop a run
        return HostInfo()
    return HostInfo(docker=health.docker, kernel=health.kernel)
