"""Generic node execution, process, and interface inspection probes."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nika.probes.collection import VerifyCollection
    from nika.runtime.base import LabRuntime


def exec_or_empty(
    runtime: LabRuntime | VerifyCollection,
    host: str,
    command: str,
    timeout: float = 10.0,
) -> str:
    try:
        return runtime.exec(host, command, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - callers read "" as a failed check
        from nika.runtime.shared.execution import note_exec_failure

        note_exec_failure(host, command, f"{type(exc).__name__}: {exc}")
        return ""


def exec_for_discovery(
    runtime: LabRuntime, host: str, command: str, timeout: float = 10.0
) -> str:
    """Retry timed-out discovery and fail rather than infer a missing capability."""
    for _ in range(3):
        output = runtime.exec(host, command, timeout=timeout)
        if not output.startswith("[TIMEOUT] "):
            return output
    raise TimeoutError(f"Discovery timed out on {host}: {command}")


def nodes_deployed(
    runtime: LabRuntime | VerifyCollection, expected: Iterable[str]
) -> bool:
    return set(expected).issubset(set(runtime.list_nodes()))


def link_up(
    runtime: LabRuntime | VerifyCollection, host: str, intf: str = "eth0"
) -> bool:
    return (
        exec_or_empty(runtime, host, f"cat /sys/class/net/{intf}/operstate").strip()
        == "up"
    )


def host_has_ipv4(
    runtime: LabRuntime | VerifyCollection, host: str, address: str, intf: str = "eth0"
) -> bool:
    output = exec_or_empty(runtime, host, f"ip -4 -o addr show dev {intf}")
    return address in output


def primary_ipv4(runtime: LabRuntime | VerifyCollection, host: str) -> str | None:
    from nika.telemetry import is_service_ipv4

    output = exec_or_empty(
        runtime,
        host,
        "ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}'",
        timeout=10,
    )
    for token in output.split():
        if is_service_ipv4(token):
            return token.split("/")[0]
    return None


def default_route_via(
    runtime: LabRuntime | VerifyCollection, host: str, gateway: str
) -> bool:
    return f"via {gateway}" in exec_or_empty(runtime, host, "ip route show default")


def process_command(process: str) -> str:
    """Command that lists the PIDs of *process*, for ``process_running`` to read.

    Linux keeps 15 characters of a process name, and ``pgrep -x`` matches
    nothing when given more.
    """
    return f"pgrep -x {process[:15]}"


def process_running(
    runtime: LabRuntime | VerifyCollection, host: str, process: str
) -> bool:
    return bool(pids(exec_or_empty(runtime, host, process_command(process))))


def pids(output: str) -> list[int]:
    """Process IDs that ``pgrep`` printed; error and timeout text is not one."""
    return [int(line) for line in output.split("\n") if line.strip().isdigit()]


def service_active(
    runtime: LabRuntime, host: str, unit: str, *, timeout: float = 10.0
) -> bool:
    return (
        exec_or_empty(
            runtime, host, f"systemctl is-active {unit}", timeout=timeout
        ).strip()
        == "active"
    )
