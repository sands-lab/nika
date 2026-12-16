"""Nokia SR Linux platform constants and gNMI readiness helpers."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Iterable

SRL_IMAGE = "ghcr.io/nokia/srlinux:24.10@sha256:20064faa8c2fbb2fa6d8812496c28bcfdad40a965da8831da43e55a1eccda14d"
SRL_TYPE = "ixr-d2l"
SRL_PASSWORD = "NokiaSrl1!"

# Memory one SR Linux router needs: Containerlab ISP labs with 10-11 SR Linux
# routers peak at 14.2-15.7 GiB with their hosts (docs/benchmarks/scenario_perf.md).
# Firecracker sizes SR Linux lab VMs from it.
ROUTER_MEMORY_MIB = 1536
# CPU one SR Linux router needs, millicores. 11-router labs use about 10 host
# cores natively; Firecracker gives 1 vCPU per router plus 1 for the guest.
ROUTER_CPU_MILLIS = 1000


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
