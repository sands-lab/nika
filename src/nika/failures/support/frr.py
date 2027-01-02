"""FRR helpers shared by routing and security failures."""

from __future__ import annotations

from nika.platforms.frr.common import (
    FRR_CONF as FRR_CONF,
)
from nika.platforms.frr.common import (
    FRR_DIR as FRR_DIR,
)
from nika.platforms.frr.common import (
    FRR_SAVE_COMMAND as FRR_SAVE_COMMAND,
)
from nika.platforms.frr.common import (
    frr_config_command as frr_config_command,
)
from nika.platforms.frr.common import (
    frr_save_config as frr_save_config,
)


def frr_config_without_housekeeping(running_config: str) -> str:
    """``running_config`` without the edits the change-window workload makes.

    That workload sets interface descriptions and edits an unused reference
    prefix-list while a trial runs, so a recovery check that compares whole
    configurations must ignore those lines. FRR may also retain an empty
    section separator after removing the injected interface.
    """
    from nika.traffic.apps.change_window import REFERENCE_LIST

    return "\n".join(
        line
        for line in running_config.splitlines()
        if line != "!"
        and not line.startswith(" description ")
        and not line.startswith(f"ip prefix-list {REFERENCE_LIST} ")
    )
