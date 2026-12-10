"""Node-side packet capture using dumpcap or tcpdump."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from datetime import datetime, timezone

from nika.runtime.base import LabRuntime
from nika.net_env.utils.iosxr.common import (
    container_interface as iosxr_container_interface,
)
from nika.net_env.utils.routeros.common import routeros_container_interface
from nika.net_env.utils.sonic.common import container_iface
from nika.service.containerlab.sonic_api import uses_sonic_router
from nika.service.containerlab.srl_api import srl_linux_intf
from nika.service.packet_capture.models import CaptureBackendKind, CaptureLimits

_SONIC_PORT = re.compile(r"Ethernet\d+")


@dataclass
class RunningCapture:
    capture_id: str
    device: str
    interface: str
    remote_path: str
    pid_path: str
    capture_backend: CaptureBackendKind
    started_at: str


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _shell_quote(value: str) -> str:
    return shlex.quote(value)


def detect_capture_backend(runtime: LabRuntime, device: str) -> CaptureBackendKind:
    output = runtime.exec(device, "command -v dumpcap || true", timeout=5)
    if output.strip():
        return "dumpcap"
    output = runtime.exec(device, "command -v tcpdump || true", timeout=5)
    if output.strip():
        return "tcpdump"
    raise RuntimeError(
        f"Node {device!r} has neither dumpcap nor tcpdump installed for packet capture"
    )


def remote_paths(capture_id: str) -> tuple[str, str]:
    remote_path = f"/tmp/capture-{capture_id}.pcapng"
    pid_path = f"/tmp/capture-{capture_id}.pid"
    return remote_path, pid_path


def capture_device(runtime: LabRuntime, device: str, interface: str) -> str:
    """Return the Linux device to capture on for the requested *interface*.

    SR Linux nodes keep their data ports as ``e1-N`` in the container's
    default netns; names such as ``ethernet-1/N`` or plan ``ethN`` map there
    (the srbase-default ``e1-N.0`` subinterfaces only see CPU traffic).
    SONiC ports ``EthernetN`` map to the container data interface ``ethK``
    that carries them. A missing device raises instead of producing an empty
    capture. RouterOS physical ports use the environment's declared layout;
    IOS XR data ports use their declared Linux interface mapping.
    """
    name = interface.strip()
    net_env = getattr(runtime, "_net_env", None)
    identities = getattr(net_env, "machine_identities", None) or {}
    identity = identities.get(device)
    if identity is not None and "routeros" in identity.capabilities:
        name = routeros_container_interface(net_env, device, name) or name
    elif identity is not None and "iosxr" in identity.capabilities:
        name = iosxr_container_interface(name) or name
    if getattr(runtime, "backend", None) == "containerlab":
        if runtime.uses_srl_router(device):
            name = srl_linux_intf(name)
        elif _SONIC_PORT.fullmatch(name) and uses_sonic_router(runtime, device):
            name = container_iface(name)
    if name == "any":
        return name
    quoted = _shell_quote(f"/sys/class/net/{name}")
    missing = runtime.exec(device, f"[ -e {quoted} ] || echo missing", timeout=5)
    if "missing" in missing:
        available = runtime.exec(device, "ls /sys/class/net 2>/dev/null", timeout=5)
        names = ", ".join(available.split()) or "unknown"
        raise ValueError(
            f"Interface {interface!r} does not exist on {device!r}. "
            f"Available interfaces: {names}."
        )
    return name


def start_capture(
    runtime: LabRuntime,
    *,
    capture_id: str,
    device: str,
    interface: str,
    capture_filter: str | None,
    limits: CaptureLimits,
) -> RunningCapture:
    interface = capture_device(runtime, device, interface)
    backend = detect_capture_backend(runtime, device)
    remote_path, pid_path = remote_paths(capture_id)
    quoted_iface = _shell_quote(interface)
    quoted_remote = _shell_quote(remote_path)
    quoted_pid = _shell_quote(pid_path)

    runtime.exec(
        device,
        f"kill $(cat {quoted_pid} 2>/dev/null) 2>/dev/null; "
        f"rm -f {quoted_remote} {quoted_pid}; true",
        timeout=10,
    )

    # Promiscuity changes emit link events that can make FRR rewrite the FIB.
    bpf = capture_filter.strip() if capture_filter else ""
    if backend == "dumpcap":
        cmd_parts = [
            "dumpcap",
            "-p",
            "-i",
            interface,
            "-w",
            remote_path,
            "-q",
            "-a",
            f"duration:{int(limits.max_duration_sec)}",
            "-c",
            str(limits.max_packets),
        ]
        if limits.max_bytes is not None:
            cmd_parts.extend(["-a", f"filesize:{limits.max_bytes}"])
        if bpf:
            cmd_parts.extend(["-f", bpf])
        capture_cmd = " ".join(shlex.quote(part) for part in cmd_parts)
    else:
        capture_cmd = (
            f"timeout {int(limits.max_duration_sec)} tcpdump -p -U -i {quoted_iface} "
            f"-w {quoted_remote} -c {limits.max_packets}"
        )
        if bpf:
            capture_cmd += f" {_shell_quote(bpf)}"

    # exec: dash keeps `sh -c CMD` as a parent, so $! would be sh and stop_capture's
    # SIGTERM would leave the writer running.
    launch = (
        f"nohup sh -c {shlex.quote('exec ' + capture_cmd)} "
        f">/tmp/capture-{capture_id}.log "
        f"2>&1 & echo $! > {quoted_pid}"
    )
    runtime.exec(device, launch, timeout=15)
    pid = runtime.exec(device, f"cat {quoted_pid}", timeout=5).strip()
    ready = ""
    if pid.isdigit():
        # A nonempty file proves the writer opened its output, including a
        # capture that has already completed its packet or duration limit.
        ready = runtime.exec(
            device,
            f'pid={pid}; i=0; while [ "$i" -lt 50 ]; do '
            f"if [ -s {quoted_remote} ]; then echo ready; break; fi; "
            'kill -0 "$pid" 2>/dev/null || break; '
            'grep -qE "^State:[[:space:]]*[ZX]" /proc/"$pid"/status '
            "2>/dev/null && break; "
            "sleep 0.1; i=$((i + 1)); done",
            timeout=10,
        ).strip()
    if ready != "ready":
        if pid.isdigit():
            runtime.exec(device, f"kill {pid} 2>/dev/null || true", timeout=5)
        runtime.exec(device, f"rm -f {quoted_pid} {quoted_remote}", timeout=5)
        log_tail = runtime.exec(
            device,
            f"tail -n 20 /tmp/capture-{capture_id}.log 2>/dev/null || true",
            timeout=5,
        )
        raise RuntimeError(f"Failed to start capture on {device}: {log_tail.strip()}")

    return RunningCapture(
        capture_id=capture_id,
        device=device,
        interface=interface,
        remote_path=remote_path,
        pid_path=pid_path,
        capture_backend=backend,
        started_at=_utc_now(),
    )


@dataclass
class StopStats:
    packet_count: int
    captured_bytes: int
    dropped_packets: int
    dumpcap_version: str | None


def _parse_int(value: str) -> int | None:
    value = value.strip()
    return int(value) if value.isdigit() else None


def stop_capture(
    runtime: LabRuntime,
    *,
    device: str,
    pid_path: str,
    remote_path: str,
    capture_backend: CaptureBackendKind | None = None,
) -> StopStats:
    quoted_pid = _shell_quote(pid_path)
    quoted_remote = _shell_quote(remote_path)
    # The capture writer flushes its last packets and the dropped-packet
    # summary on SIGTERM; wait (up to 2 s) for it to exit before reading the
    # file instead of a fixed sleep.
    runtime.exec(
        device,
        f"if [ -f {quoted_pid} ]; then pid=$(cat {quoted_pid}); "
        'kill "$pid" 2>/dev/null; i=0; '
        'while kill -0 "$pid" 2>/dev/null && [ "$i" -lt 20 ]; do '
        "sleep 0.1; i=$((i + 1)); done; fi; true",
        timeout=10,
    )

    size_raw = runtime.exec(
        device,
        f"if [ -f {quoted_remote} ]; then wc -c < {quoted_remote}; else echo missing; fi",
        timeout=10,
    )
    captured_bytes = _parse_int(size_raw)
    if captured_bytes is None or captured_bytes == 0:
        log_path = _shell_quote(re.sub(r"\.pid$", ".log", pid_path))
        log = runtime.exec(device, f"tail -n 20 {log_path} 2>/dev/null", timeout=5)
        raise FileNotFoundError(
            f"Capture produced no file on {device!r}: {remote_path}. {log.strip()}"
        )

    packet_count = 0
    count_output = runtime.exec(
        device,
        f"tcpdump -r {quoted_remote} -n 2>/dev/null | wc -l",
        timeout=30,
    )
    packet_count = _parse_int(count_output) or 0

    dropped_packets = 0
    # Only this capture's log; other captures on the node have their own.
    quoted_log = _shell_quote(re.sub(r"\.pid$", ".log", pid_path))
    log_output = runtime.exec(
        device,
        f"grep -E 'dropped|captured' {quoted_log} 2>/dev/null | tail -n 1 || true",
        timeout=5,
    )
    dropped_match = re.search(r"(\d+)\s+packets?\s+dropped", log_output, re.IGNORECASE)
    if dropped_match:
        dropped_packets = int(dropped_match.group(1))

    dumpcap_version = None
    if capture_backend != "tcpdump":
        version_output = runtime.exec(
            device, "dumpcap -v 2>&1 | head -n 1 || true", timeout=5
        )
        if version_output.strip():
            dumpcap_version = version_output.strip().splitlines()[0]

    return StopStats(
        packet_count=packet_count,
        captured_bytes=captured_bytes,
        dropped_packets=dropped_packets,
        dumpcap_version=dumpcap_version,
    )
