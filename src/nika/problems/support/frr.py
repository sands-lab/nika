"""FRR helpers shared by routing and security failures."""

from __future__ import annotations

import shlex
from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nika.runtime.base import LabRuntime

FRR_DIR = "/etc/frr"
FRR_CONF = f"{FRR_DIR}/frr.conf"
# Persist the running config without leaving a pre-fault copy; see frr_save_config.
FRR_SAVE_COMMAND = f"vtysh -c 'write memory' >/dev/null 2>&1; rm -f {FRR_DIR}/*.sav"


def frr_save_config(runtime: "LabRuntime", device: str) -> None:
    """Persist the running config to ``frr.conf`` without leaving a pre-fault copy.

    With ``service integrated-vtysh-config`` FRR renames the previous
    ``frr.conf`` to ``frr.conf.sav`` on ``write memory``. Split-config labs
    write ``bgpd.conf.sav`` the same way. Those files would diff straight to
    the injected change, so drop every ``.sav`` under ``/etc/frr`` after the write.
    """
    runtime.exec(device, FRR_SAVE_COMMAND)


def frr_rewrite_saved_configs(
    runtime: "LabRuntime", devices: Iterable[str], timestamp: float
) -> None:
    """Recreate every device's saved FRR config files with one modification time.

    A fault that persists its change rewrites only its own router's config,
    which would otherwise be the one file with a recent birth and change time.
    The content stays the same.
    """
    from nika.runtime.shared.config_files import rewrite_saved_config_files

    rewrite_saved_config_files(runtime.exec, devices, FRR_DIR, "*.conf", timestamp)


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
    configurations must ignore those lines.
    """
    from nika.traffic.apps.change_window import REFERENCE_LIST

    return "\n".join(
        line
        for line in running_config.splitlines()
        if not line.startswith(" description ")
        and not line.startswith(f"ip prefix-list {REFERENCE_LIST} ")
    )
