"""Generic ICMP, MTU, HTTP, iperf3, and TCP socket measurement primitives."""

from __future__ import annotations

import json
import re
import shlex
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from nika.probes.collection import (
    VerifyCollection,
    VerifyCommand,
    collect_verify_commands,
    http_command,
    mesh_ping_command,
    ping_command,
)
from nika.probes.exec import exec_or_empty

if TYPE_CHECKING:
    from nika.runtime.base import LabRuntime


def ping_ok(
    runtime: LabRuntime | VerifyCollection, host: str, target: str, *, count: int = 1
) -> bool:
    output = exec_or_empty(runtime, host, ping_command(target, count=count), timeout=15)
    return f"{count} received" in output or f"{count} packets received" in output


@dataclass(frozen=True)
class PingStats:
    transmitted: int
    received: int
    loss_percent: float
    rtt_avg_ms: float | None
    rtt_mdev_ms: float | None
    raw: str
    rtt_min_ms: float | None = None


def parse_ping_stats(output: str, *, count: int) -> PingStats:
    transmitted = count
    received = 0
    loss_percent = 100.0
    rtt_min_ms: float | None = None
    rtt_avg_ms: float | None = None
    rtt_mdev_ms: float | None = None
    for line in output.splitlines():
        if "packets transmitted" in line:
            parts = line.split(",")
            for part in parts:
                part = part.strip()
                if part.endswith("packets transmitted"):
                    transmitted = int(part.split()[0])
                elif part.endswith("received"):
                    received = int(part.split()[0])
                elif "packet loss" in part:
                    loss_percent = float(part.split("%")[0].strip())
        if "rtt min/avg/max" in line or "round-trip min/avg/max" in line:
            stats = line.split("=")[-1].strip().split()[0]
            fields = stats.split("/")
            if len(fields) >= 2:
                rtt_min_ms = float(fields[0])
                rtt_avg_ms = float(fields[1])
            if len(fields) >= 4:
                rtt_mdev_ms = float(fields[3])
    return PingStats(
        transmitted=transmitted,
        received=received,
        loss_percent=loss_percent,
        rtt_avg_ms=rtt_avg_ms,
        rtt_mdev_ms=rtt_mdev_ms,
        raw=output,
        rtt_min_ms=rtt_min_ms,
    )


def ping_stats(
    runtime: LabRuntime,
    host: str,
    target: str,
    *,
    count: int = 20,
    interval_sec: float = 0.2,
    packet_size: int | None = None,
    df: bool = False,
    tos: int | None = None,
) -> PingStats:
    """Run ping and parse loss and RTT statistics."""
    size_arg = f" -s {packet_size}" if packet_size is not None else ""
    interval_arg = f" -i {interval_sec}" if interval_sec > 0 else ""
    df_arg = " -M do" if df else ""
    df_arg += f" -Q {tos}" if tos is not None else ""
    timeout = max(15.0, count * (interval_sec + 1.0) + 5.0)
    output = exec_or_empty(
        runtime,
        host,
        f"ping -c {count}{size_arg}{interval_arg}{df_arg} -W 2 {target}",
        timeout=timeout,
    )
    return parse_ping_stats(output, count=count)


def ping_unreachable(
    runtime: LabRuntime | VerifyCollection,
    host: str,
    targets: Iterable[str],
    *,
    count: int = 3,
    netns: str | None = None,
) -> list[str]:
    """Ping every target concurrently from ``host`` in one exec.

    Returns the targets that did not answer all ``count`` probes. ``netns``
    runs ping in that network namespace (e.g. the SR Linux data plane).
    """
    wanted = sorted(set(targets))
    if not wanted:
        return []
    requests = [
        VerifyCommand(host, mesh_ping_command(target, count=count, netns=netns), 30)
        for target in wanted
    ]
    observations = (
        runtime
        if isinstance(runtime, VerifyCollection)
        else collect_verify_commands(runtime, requests)
    )
    return [
        target
        for target, request in zip(wanted, requests, strict=True)
        if parse_ping_stats(
            exec_or_empty(observations, host, request.command), count=count
        ).received
        != count
    ]


def _frag_needed_in_output(output: str) -> bool:
    lower = output.lower()
    return any(
        token in lower
        for token in (
            "frag needed",
            "fragmentation needed",
            "message too long",
            "frag-needed",
        )
    )


def ping_df_probe(
    runtime: LabRuntime,
    host: str,
    target: str,
    *,
    packet_size: int,
    count: int = 3,
) -> tuple[bool, bool, str]:
    """Return ``(ok, saw_frag_needed, raw)`` for a DF ping of ``packet_size``."""
    stats = ping_stats(
        runtime, host, target, count=count, packet_size=packet_size, df=True
    )
    ok = stats.received >= 1
    return ok, _frag_needed_in_output(stats.raw), stats.raw


def ping_mtu_blackhole(
    runtime: LabRuntime,
    host: str,
    target: str,
    *,
    small_size: int = 64,
    large_size: int = 1400,
) -> bool:
    """True when small DF packets pass and large DF packets fail without Frag Needed."""
    small_ok, _, _ = ping_df_probe(runtime, host, target, packet_size=small_size)
    large_ok, saw_frag, _ = ping_df_probe(runtime, host, target, packet_size=large_size)
    return small_ok and not large_ok and not saw_frag


def http_ok(runtime: LabRuntime | VerifyCollection, host: str, url: str) -> bool:
    output = exec_or_empty(
        runtime,
        host,
        http_command(url),
        timeout=20,
    )
    return output.strip() == "200"


def http_time_ms(runtime: LabRuntime, host: str, url: str) -> float | None:
    output = exec_or_empty(
        runtime,
        host,
        f"curl -s -o /dev/null -w '%{{http_code}} %{{time_total}}' "
        f"--connect-timeout 5 --max-time 20 {url}",
        timeout=25,
    ).strip()
    parts = output.split()
    if len(parts) != 2:
        return None
    code, total = parts[0], parts[1]
    if code not in {"200", "206"}:
        return None
    try:
        return float(total) * 1000.0
    except ValueError:
        return None


def http_body_time_ms(
    runtime: LabRuntime,
    host: str,
    url: str,
    *,
    max_bytes: int = 8192,
    max_time_sec: int = 15,
) -> float | None:
    """Download up to ``max_bytes`` of the response body and return total time in ms."""
    output = exec_or_empty(
        runtime,
        host,
        f"curl -s -o /dev/null -w '%{{http_code}} %{{time_total}}' --connect-timeout 5 "
        f"--max-time {max_time_sec} --range 0-{max_bytes - 1} {url}",
        timeout=float(max_time_sec + 10),
    ).strip()
    parts = output.split()
    if len(parts) != 2 or parts[0] not in {"200", "206"}:
        return None
    try:
        return float(parts[1]) * 1000.0
    except ValueError:
        return None


@dataclass(frozen=True)
class HttpDownloadStats:
    """One single-connection HTTP GET measurement."""

    ok: bool
    http_code: str
    time_total_s: float | None
    size_bytes: float | None
    throughput_bps: float | None
    raw: str = ""
    exit_code: int | None = None


def http_download_stats(
    runtime: LabRuntime,
    host: str,
    url: str,
    *,
    max_time_sec: int = 180,
    connect_timeout_sec: int = 10,
    max_bytes: int | None = None,
    output_path: str = "/dev/null",
    compressed: bool = False,
) -> HttpDownloadStats:
    """Download a URL over a new TCP connection and measure throughput.

    When ``max_bytes`` is set, uses HTTP Range to cap the transfer (faster
    probes that still exercise sustained bulk TCP).
    """
    range_arg = f" --range 0-{max_bytes - 1}" if max_bytes is not None else ""
    encoding_arg = " --compressed" if compressed else ""
    output = exec_or_empty(
        runtime,
        host,
        f"curl -s -o {shlex.quote(output_path)} "
        "-w '%{http_code} %{time_total} %{size_download}' "
        f"--connect-timeout {connect_timeout_sec} --max-time {max_time_sec} "
        f"--http1.1{range_arg}{encoding_arg} {shlex.quote(url)}; "
        "result=$?; printf ' %s' \"$result\"",
        timeout=float(max_time_sec + 20),
    ).strip()
    parts = output.split()
    if len(parts) != 4:
        return HttpDownloadStats(
            ok=False,
            http_code="",
            time_total_s=None,
            size_bytes=None,
            throughput_bps=None,
            raw=output,
        )
    code, total_s, size_s, exit_s = parts
    try:
        time_total = float(total_s)
        size_bytes = float(size_s)
        exit_code = int(exit_s)
    except ValueError:
        return HttpDownloadStats(
            ok=False,
            http_code=code,
            time_total_s=None,
            size_bytes=None,
            throughput_bps=None,
            raw=output,
        )
    ok = code in {"200", "206"} and time_total > 0 and size_bytes > 0
    bps = (size_bytes * 8.0 / time_total) if ok else None
    return HttpDownloadStats(
        ok=ok,
        http_code=code,
        time_total_s=time_total,
        size_bytes=size_bytes,
        throughput_bps=bps,
        raw=output,
        exit_code=exit_code,
    )


# Fixed client ports for ECMP flow sweeps. Each port is its own 5-tuple, so a
# selector hashes every flow to the same member on every read.
HTTP_FLOW_PORTS = tuple(10007 + 211 * index for index in range(32))
_HTTP_FLOWS = r"""
import socket, struct, sys, time
from concurrent.futures import ThreadPoolExecutor
host, port, path = sys.argv[1], int(sys.argv[2]), sys.argv[3]
ports = [int(p) for p in sys.argv[4].split(",") if p]
def fetch(local):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # Reset on close, so the next read can reuse the same port at once.
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    sock.settimeout(6)
    try:
        sock.bind(("0.0.0.0", local))
        sock.connect((host, port))
        sock.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
        if sock.recv(64).split(b" ")[1:2] == [b"200"]:
            return local
    except OSError:
        pass
    finally:
        sock.close()
    return None
# A few flows at a time keep the burst within a software switch's queue. A
# missing entry fails every attempt of its 5-tuple, so one retry of the
# unanswered ports separates a dropped packet from a broken path.
with ThreadPoolExecutor(max_workers=8) as pool:
    answered = {p for p in pool.map(fetch, ports) if p is not None}
    missing = [p for p in ports if p not in answered]
    if missing:
        time.sleep(0.25)
        answered.update(p for p in pool.map(fetch, missing) if p is not None)
print("answered", *sorted(answered))
"""


def http_flows(
    runtime: LabRuntime, src: str, url: str, ports: tuple[int, ...] = HTTP_FLOW_PORTS
) -> dict[str, object]:
    """Fetch ``url`` from ``src`` once per fixed client port.

    ``http_ok`` holds when every flow answered. ``control_ok`` holds when some
    flow answered, so the endpoints and the other ECMP paths still serve.
    """
    from urllib.parse import urlparse

    parsed = urlparse(url)
    output = exec_or_empty(
        runtime,
        src,
        f"python3 -c {shlex.quote(_HTTP_FLOWS)} {shlex.quote(parsed.hostname or '')} "
        f"{parsed.port or 80} {shlex.quote(parsed.path or '/')} "
        f"{','.join(map(str, ports))}",
        timeout=60,
    )
    line = next(
        (row for row in output.splitlines() if row.startswith("answered")), None
    )
    if line is None:
        return {"error": f"flow sweep did not report: {output[-300:]}"}
    answered = {int(port) for port in line.split()[1:]}
    return {
        "http_ok": answered == set(ports),
        "control_ok": bool(answered),
        "flows": len(ports),
        "answered": len(answered & set(ports)),
        "failed_ports": sorted(set(ports) - answered),
    }


def median_float(values: list[float]) -> float | None:
    """Return the median of ``values``, or None when empty."""
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def median_throughput_bps(
    runtime: LabRuntime,
    host: str,
    url: str,
    *,
    trials: int = 3,
    max_time_sec: int = 180,
    max_bytes: int | None = None,
) -> float | None:
    """Median single-connection HTTP download throughput over ``trials``."""
    values: list[float] = []
    for _ in range(trials):
        stats = http_download_stats(
            runtime,
            host,
            url,
            max_time_sec=max_time_sec,
            max_bytes=max_bytes,
        )
        if stats.ok and stats.throughput_bps is not None:
            values.append(stats.throughput_bps)
    return median_float(values)


def start_iperf3_server(runtime: LabRuntime, host: str, port: int) -> str | None:
    """Start a one-shot iperf3 server and wait until it listens; return its PID."""
    probe = (
        f'awk \'$4 == "0A" && $2 ~ /:{port:04X}$/ '
        f'{{print ":{port} inode=" $10}}\' /proc/net/tcp /proc/net/tcp6 2>/dev/null'
    )
    # Never consume a listener belonging to scenario traffic or another probe.
    if f":{port}" in exec_or_empty(runtime, host, probe, timeout=5):
        return None
    output = runtime.exec(
        host,
        f"nohup iperf3 -s -p {port} -1 >/dev/null 2>&1 & echo $!",
        timeout=10,
    )
    tokens = output.split()
    pid = tokens[-1] if tokens and tokens[-1].isdigit() else None
    if pid is None:
        return None
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        listeners = exec_or_empty(
            runtime, host, f"{probe}; ls -l /proc/{pid}/fd 2>/dev/null", timeout=5
        )
        if any(
            f"socket:[{inode}]" in listeners
            for inode in re.findall(rf"^:{port} inode=(\d+)$", listeners, re.M)
        ):
            return pid
        time.sleep(0.1)
    stop_iperf3_server(runtime, host, pid)
    return None


def stop_iperf3_server(runtime: LabRuntime, host: str, pid: str | None) -> None:
    # Kill only the server started here; scenario background iperf3 stays up.
    if pid:
        runtime.exec(host, f"kill {pid} 2>/dev/null || true", timeout=5)


@dataclass(frozen=True)
class TcpSocketStats:
    local: str
    peer: str
    cookie: str
    receive_buffer: int
    bytes_received: int


def parse_tcp_socket_stats(output: str) -> list[TcpSocketStats]:
    sockets = []
    for line in output.splitlines():
        fields = line.split()
        if fields[:1] == ["ESTAB"]:
            fields = fields[1:]
        if len(fields) < 4 or not all(field.isdigit() for field in fields[:2]):
            continue
        cookie = re.search(r"\bsk:(\w+)", line)
        buffer = re.search(r"\brb(\d+)", line)
        received = re.search(r"\bbytes_received:(\d+)", line)
        if cookie is None or buffer is None:
            raise ValueError(f"TCP socket identity or receive buffer missing: {line}")
        sockets.append(
            TcpSocketStats(
                fields[2],
                fields[3],
                cookie[1],
                int(buffer[1]),
                int(received[1]) if received else 0,
            )
        )
    return sockets


def tcp_socket_stats(runtime: LabRuntime, host: str) -> list[TcpSocketStats]:
    """Read established TCP socket identities, buffers, and delivered bytes."""
    output = runtime.exec(
        host,
        "ss -tinemHO state established; printf '\\nstatus=%s\\n' \"$?\"",
        timeout=10,
    ).strip()
    body, _, status = output.rpartition("\n")
    if status != "status=0":
        raise RuntimeError(f"Cannot inspect TCP sockets on {host}: {output}")
    return parse_tcp_socket_stats(body)


def iperf_throughput_bps(
    runtime: LabRuntime,
    src_host: str,
    dst_host: str,
    dst_ip: str,
    *,
    duration_sec: int = 3,
    port: int = 5201,
) -> float | None:
    """Run a short iperf3 TCP transfer and return bits/sec (or None on failure)."""
    bps, _ = iperf_tcp_metrics(
        runtime, src_host, dst_host, dst_ip, duration_sec=duration_sec, port=port
    )
    return bps


def iperf_tcp_metrics(
    runtime: LabRuntime,
    src_host: str,
    dst_host: str,
    dst_ip: str,
    *,
    duration_sec: int = 3,
    port: int = 5201,
) -> tuple[float | None, int | None]:
    """Run iperf3 and return (bits_per_second, retransmits) or (None, None)."""
    pid = start_iperf3_server(runtime, dst_host, port)
    if pid is None:
        return None, None
    try:
        # Capture JSON on stdout; file redirects are unreliable through some
        # exec shells.
        raw = exec_or_empty(
            runtime,
            src_host,
            f"iperf3 -c {dst_ip} -p {port} -t {duration_sec} -J 2>/dev/null || true",
            timeout=float(duration_sec + 15),
        )
    finally:
        stop_iperf3_server(runtime, dst_host, pid)
    raw = raw.strip()
    if not raw.startswith("{"):
        # Some wrappers prepend status lines; keep from first JSON object.
        idx = raw.find("{")
        if idx < 0:
            return None, None
        raw = raw[idx:]
    try:
        data = json.loads(raw)
        if data.get("error"):
            return None, None
        end = data.get("end") or {}
        # Delivered rate: the sender's count includes data still sitting in its
        # socket buffer, which a short test against a slow path inflates.
        summary = end.get("sum_received") or end.get("sum_sent") or end.get("sum") or {}
        bps = float(summary.get("bits_per_second") or 0.0)
        retrans = (end.get("sum_sent") or summary).get("retransmits")
        retrans_int = int(retrans) if retrans is not None else None
        return (bps if bps > 0 else None, retrans_int)
    except Exception:  # noqa: BLE001
        return None, None
