"""Node-side packet capture using dumpcap or tcpdump."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from shlex import join, quote

from nika.platforms import get_platform, platform_for_capabilities
from nika.runtime.base import LabRuntime
from nika.service.containerlab.sonic_api import uses_sonic_router
from nika.service.packet_capture.artifact import (
    remote_meta_path,
    validate_capture_id,
)
from nika.service.packet_capture.models import (
    CaptureBackendKind,
    CaptureLimits,
    CaptureMeta,
)

_START_POLLS = 50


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
    cid = validate_capture_id(capture_id)
    remote_path = f"/tmp/capture-{cid}.pcapng"
    pid_path = f"/tmp/capture-{cid}.pid"
    return remote_path, pid_path


def _run_silent(
    runtime: LabRuntime, device: str, command: str, *, timeout: int
) -> None:
    # Successful commands are silent. Runtimes can return errors and timeouts as text.
    error = runtime.exec(device, command, timeout=timeout).strip()
    if error:
        raise RuntimeError(f"Packet capture on {device!r} failed: {error}")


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
    identity = getattr(net_env, "machine_identities", {}).get(device)
    platform = (
        platform_for_capabilities(identity.capabilities)
        if identity is not None
        else None
    )
    if (
        platform is not None
        and platform.native_kathara
        and platform.capture_interface is not None
    ):
        name = platform.capture_interface(net_env, device, name) or name
    if runtime.backend == "containerlab":
        clab_profile: str | None = None
        if runtime.uses_srl_router(device):
            clab_profile = "nokia_srlinux"
        elif uses_sonic_router(runtime, device):
            clab_profile = "sonic"
        clab_platform = get_platform(clab_profile)
        if clab_platform is not None and clab_platform.capture_interface is not None:
            name = clab_platform.capture_interface(net_env, device, name) or name
    if name == "any":
        return name
    quoted = quote(f"/sys/class/net/{name}")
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
) -> CaptureMeta:
    interface = capture_device(runtime, device, interface)
    backend = detect_capture_backend(runtime, device)
    remote_path, pid_path = remote_paths(capture_id)
    quoted_remote = quote(remote_path)
    quoted_pid = quote(pid_path)
    log = quote(pid_path.removesuffix(".pid") + ".log")
    # GNU timeout treats zero as unlimited. Keep sub-second requests positive.
    duration = f"{limits.max_duration_sec:g}"

    # Promiscuity changes emit link events that can make FRR rewrite the FIB.
    bpf = capture_filter.strip() if capture_filter else ""
    common = ["-i", interface, "-w", remote_path, "-c", str(limits.max_packets)]
    if backend == "dumpcap":
        cmd = ["dumpcap", "-p", *common, "-q", "-a", f"duration:{duration}"]
        if limits.max_bytes is not None:
            cmd.extend(["-a", f"filesize:{limits.max_bytes}"])
        if bpf:
            cmd.extend(["-f", bpf])
    else:
        # Let timeout reap a TERM-resistant child within our 2 s stop window.
        cmd = ["timeout", "-k", "1", duration, "tcpdump", "-p", "-U", *common]
        if bpf:
            cmd.extend(["--", bpf])

    # Launch directly so $! identifies the writer (or timeout) without a parent shell.
    launch = (
        f"nohup {join(cmd)} </dev/null >{log} 2>&1 & "
        f'echo $! > {quoted_pid} || kill "$!" 2>/dev/null'
    )
    try:
        _run_silent(runtime, device, launch, timeout=15)
        # The writer can publish its header and exit between the file and PID checks.
        ready = runtime.exec(
            device,
            f'pid=$(cat {quoted_pid}); i=0; while [ "$pid" -gt 1 ] 2>/dev/null '
            f'&& [ "$i" -lt {_START_POLLS} ] && [ ! -s {quoted_remote} ]; do '
            'kill -0 "$pid" 2>/dev/null || break; '
            'grep -qE "^State:[[:space:]]*[ZX]" /proc/"$pid"/status '
            "2>/dev/null && break; "
            "sleep 0.1; i=$((i + 1)); done; "
            f'if [ "$pid" -gt 1 ] 2>/dev/null && [ -s {quoted_remote} ]; then echo ready; fi',
            timeout=10,
        ).strip()
        if ready != "ready":
            tail = runtime.exec(
                device, f"tail -n 20 {log} 2>/dev/null || true", timeout=5
            )
            raise RuntimeError(f"Failed to start capture on {device}: {tail.strip()}")

        return CaptureMeta(
            capture_id=capture_id,
            device=device,
            interface=interface,
            capture_filter=capture_filter,
            limits=limits,
            remote_path=remote_path,
            pid_path=pid_path,
            capture_backend=backend,
            started_at=datetime.now(UTC).isoformat(),
        )
    except BaseException as error:
        discard_capture(runtime, device, capture_id, error)
        raise


def _stop_writer(
    runtime: LabRuntime, device: str, pid_path: str, remote_path: str
) -> None:
    # A completed writer may have left a reused PID or an unreaped zombie.
    # Check the unique log or output path before signalling. Wait up to 2 s
    # for SIGTERM to flush the last packets and the drop summary.
    log = quote(pid_path.removesuffix(".pid") + ".log")
    _run_silent(
        runtime,
        device,
        f"""
        pid=$(cat {quote(pid_path)} 2>/dev/null)
        writer_alive() {{
            [ "$pid" -gt 1 ] || return 1
            [ "/proc/$pid/fd/1" -ef {log} ] && return 0
            grep -Eq "^(dumpcap|tcpdump|timeout)$" "/proc/$pid/comm" &&
                grep -Fq {quote(remote_path)} "/proc/$pid/cmdline"
        }} 2>/dev/null
        if writer_alive; then
            kill "$pid" 2>/dev/null
            i=0
            while [ "$i" -lt 20 ] && writer_alive; do
                sleep 0.1
                i=$((i + 1))
            done
            if writer_alive && ! grep -qx timeout "/proc/$pid/comm" 2>/dev/null; then
                kill -KILL "$pid" 2>/dev/null
                sleep 0.1
            fi
            if writer_alive; then echo "writer $pid did not stop"; exit 1; fi
        fi
        rm -f {quote(pid_path)}
        """,
        timeout=10,
    )


def discard_capture(
    runtime: LabRuntime, device: str, capture_id: str, error: BaseException
) -> None:
    """Roll back a launch that never returned a usable capture ID."""
    remote, pid = remote_paths(capture_id)
    log = pid.removesuffix(".pid") + ".log"
    try:
        _stop_writer(runtime, device, pid, remote)
        _run_silent(
            runtime,
            device,
            join(["rm", "-f", remote, log, remote_meta_path(capture_id)]),
            timeout=5,
        )
    except Exception as cleanup:  # noqa: BLE001 - preserve original error while noting discard failure
        error.add_note(f"Could not discard capture {capture_id}: {cleanup}")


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
    _stop_writer(runtime, device, pid_path, remote_path)
    quoted_remote = quote(remote_path)
    quoted_log = quote(pid_path.removesuffix(".pid") + ".log")
    size_raw = runtime.exec(
        device,
        f"if [ -f {quoted_remote} ]; then wc -c < {quoted_remote}; else echo missing; fi",
        timeout=10,
    )
    captured_bytes = _parse_int(size_raw)
    if captured_bytes is None or captured_bytes == 0:
        log = runtime.exec(device, f"tail -n 20 {quoted_log} 2>/dev/null", timeout=5)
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
