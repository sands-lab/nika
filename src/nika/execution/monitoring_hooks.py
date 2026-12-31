"""Host-side resource monitoring hooks registered by :mod:`nika.metrics.stack`.

Keeps :mod:`nika.execution` free of upward imports into :mod:`nika.metrics` while
allowing environment startup to attach the checkout's Prometheus exporter when
observability is enabled.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

logger = logging.getLogger(__name__)

StartMonitoringHook = Callable[[], bool]

_start_monitoring: StartMonitoringHook | None = None
_warned_unregistered: bool = False


def register_monitoring_hooks(
    *,
    start_monitoring: StartMonitoringHook | None = None,
) -> None:
    """Register the resource monitoring startup callback."""
    global _start_monitoring, _warned_unregistered
    if start_monitoring is not None:
        _start_monitoring = start_monitoring
        _warned_unregistered = False


def is_monitoring_hook_registered() -> bool:
    """Return whether a resource monitoring hook has been registered."""
    return _start_monitoring is not None


def start_monitoring_hook() -> bool:
    """Run the registered resource monitoring hook, if any."""
    global _warned_unregistered
    if _start_monitoring is None:
        if not _warned_unregistered:
            _warned_unregistered = True
            logger.warning(
                "Resource monitoring hook is not registered; import "
                "nika.metrics.stack or call ensure_monitoring_hooks_registered() "
                "to enable resource_metrics."
            )
        return False
    return _start_monitoring()
