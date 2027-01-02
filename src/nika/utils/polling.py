"""Generic polling helper shared across runtime, scenarios, failures, and workflows."""

from __future__ import annotations

import time
from collections.abc import Callable

from nika.utils.logger import system_logger


def wait_until(
    predicate: Callable[[], object],
    timeout_s: float,
    *,
    interval_s: float = 1.0,
) -> bool:
    """Poll ``predicate`` until it returns truthy or ``timeout_s`` elapses."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if predicate():
                return True
        except Exception as exc:  # noqa: BLE001 - target daemon may still be restarting
            if time.monotonic() >= deadline:
                system_logger.debug(f"Poll check timed out after {timeout_s}s: {exc}")
                return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval_s)
