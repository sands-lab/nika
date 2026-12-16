"""Host-wide locks shared by every NIKA process and thread."""

from __future__ import annotations

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def host_file_lock(
    path: Path, *, blocking: bool = True, shared: bool = False
) -> Iterator[None]:
    """Lock *path* exclusively by default, or share the lock with other readers."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(fh.fileno(), mode if blocking else mode | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
