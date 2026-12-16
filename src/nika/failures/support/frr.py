"""FRR helpers shared by routing and security failures."""

from __future__ import annotations

import shlex

from nika.runtime.shared.frr import FRR_CONF as FRR_CONF
from nika.runtime.shared.frr import FRR_DIR as FRR_DIR
from nika.runtime.shared.frr import FRR_SAVE_COMMAND as FRR_SAVE_COMMAND
from nika.runtime.shared.frr import (
    frr_rewrite_saved_configs as frr_rewrite_saved_configs,
)
from nika.runtime.shared.frr import frr_save_config as frr_save_config


def frr_config_command(*lines: str) -> str:
    """One vtysh process that applies ``lines`` as a single configuration session.

    FRR 10 mgmtd commits every northbound change of a plain ``configure
    terminal`` on its own, so a multi-line change leaves a burst of commits
    milliseconds apart. A file-locked session stages the lines and applies
    them with one ``mgmt commit apply``, which is one commit-history entry like
    an operator's change.
    """
    parts = ["configure terminal file-lock", *lines, "mgmt commit apply", "end"]
    return "vtysh " + " ".join(f"-c {shlex.quote(part)}" for part in parts)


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
