"""SR Linux adapter lookup for failure implementations."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nika.runtime.base import LabRuntime, RuntimeCapabilityError

if TYPE_CHECKING:
    from nika.service.containerlab.adapters import LabRuntimeContainerlabAPI


def srl_api(runtime: LabRuntime) -> LabRuntimeContainerlabAPI:
    """Require the SR Linux adapter before issuing router commands."""
    from nika.service.containerlab.adapters import LabRuntimeContainerlabAPI

    api = runtime.lab_api
    if not isinstance(api, LabRuntimeContainerlabAPI):
        raise RuntimeCapabilityError(
            "SR Linux operations require a Containerlab adapter."
        )
    return api
