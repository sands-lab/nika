"""Polling helper shared by failure inject/recover steps."""

import time

from nika.utils.logger import system_logger


def wait_until(predicate, timeout_s: float, *, interval_s: float = 1.0) -> bool:
    """Poll ``predicate`` until it returns true or ``timeout_s`` elapses."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if predicate():
                return True
        except Exception as exc:  # noqa: BLE001 - daemon may still be restarting
            if time.monotonic() >= deadline:
                system_logger.debug(
                    f"Failure check timed out after {timeout_s}s: {exc}"
                )
                return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval_s)
