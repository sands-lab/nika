"""Nokia SR Linux platform constants and gNMI readiness helpers."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Iterable

from nika.platforms.srlinux.common import (
    SRL_IMAGE as SRL_IMAGE,
)
from nika.platforms.srlinux.common import (
    SRL_PASSWORD as SRL_PASSWORD,
)
from nika.platforms.srlinux.common import (
    SRL_TYPE as SRL_TYPE,
)


def gnmi_ready(mgmt_ipv4: str, *, password: str = SRL_PASSWORD) -> bool:
    """Return True when the SR Linux gNMI endpoint responds to a hostname get."""
    result = subprocess.run(
        [
            "gnmic",
            "-a",
            f"{mgmt_ipv4}:57400",
            "--timeout",
            "5s",
            "-u",
            "admin",
            "-p",
            password,
            "-e",
            "json_ietf",
            "--skip-verify",
            "get",
            "--path",
            "/system/name/host-name",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def wait_for_gnmi(
    mgmt_ipv4s: Iterable[str],
    *,
    timeout_sec: float,
    password: str = SRL_PASSWORD,
) -> None:
    """Wait until every SR Linux management IPv4 answers gNMI, or raise."""
    pending = set(mgmt_ipv4s)
    deadline = time.time() + timeout_sec
    while time.time() < deadline and pending:
        for addr in list(pending):
            if gnmi_ready(addr, password=password):
                pending.discard(addr)
        if pending:
            time.sleep(5)
    if pending:
        raise RuntimeError(
            f"gNMI not ready within {timeout_sec}s on: {sorted(pending)}"
        )
