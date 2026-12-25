"""Stateless HTTP and TCP stream measurement helpers shared across perf probes."""

from __future__ import annotations

import re
import shlex
from typing import Any

from nika.probes.exec import exec_or_empty
from nika.probes.network import http_download_stats, median_float
from nika.validation.symptom.leftovers import HELPER
from nika.validation.symptom.tcp_counters import tcp_ext_counters

# A service counts as degraded when its median latency grows this much.
SLOWDOWN_FACTOR = 5.0
SLOWDOWN_MIN_MS = 25.0
ERROR_RATE_MIN = 0.4
HEALTHY_ERROR_RATE_MAX = 0.2
CONTROL_MIN_RATIO = 0.5
MAX_LOSS_PERCENT = 5.0

# Start before injection. An empty connection asks the sink for a snapshot,
# so reading counters never requires starting a process on the starved host.
SINK_PORT = 19620
_SINK_SRC = """
import socket, sys, time
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(('0.0.0.0', int(sys.argv[1])))
s.listen(4)
stalled = duration = 0
while True:
    c, _ = s.accept()
    with c:
        try:
            if 'measure' not in sys.argv:
                while c.recv(262144):
                    pass
                continue
            if not c.recv(262144):
                with open('/proc/net/netstat') as f:
                    rows = ''.join(line for line in f if line.startswith('TcpExt:'))
                c.sendall((f'STALLED {stalled} {duration}\\n' + rows).encode())
                continue
            # A quiet network wakes the read after 10 ms. A much longer
            # wait means the receiving process could not run on time.
            c.settimeout(0.01)
            while True:
                start = time.monotonic_ns()
                try:
                    if not c.recv(262144):
                        break
                except socket.timeout:
                    pass
                elapsed = time.monotonic_ns() - start
                duration += elapsed
                if elapsed >= 50_000_000:
                    stalled += elapsed - 10_000_000
        except OSError:
            pass
"""
STREAM_BYTES = 64 * 1024 * 1024
STREAM_SEC = 15
STREAM_RUNS = 3
# Share of the sender's busy time spent waiting on the receiver's advertised
# window (Linux tcp_info ``tcpi_rwnd_limited / tcpi_busy_time``).
RECEIVER_MIN_RWND_SHARE = 0.2
HEALTHY_RWND_SHARE_MAX = 0.1
# A starved receiver must also cut bulk goodput to at most this share of its
# healthy reading; a bottleneck signal alone moves with host load.
RECEIVER_MAX_THROUGHPUT_RATIO = 0.50
# Offset of tcpi_busy_time, tcpi_rwnd_limited, tcpi_sndbuf_limited (u64 us)
# in struct tcp_info (include/uapi/linux/tcp.h, Linux >= 4.10).
_TCP_INFO_LIMITS_OFFSET = 168


def http_samples(
    runtime: Any, host: str, url: str, *, samples: int, timeout_sec: int
) -> dict[str, Any]:
    times_ms: list[float] = []
    codes: list[str] = []
    for _ in range(samples):
        stats = http_download_stats(
            runtime,
            host,
            url,
            max_time_sec=timeout_sec,
            connect_timeout_sec=min(3, timeout_sec),
        )
        codes.append(stats.http_code)
        if stats.ok and stats.time_total_s is not None:
            times_ms.append(stats.time_total_s * 1000.0)
    return {
        "observer": host,
        "url": url,
        "attempts": samples,
        "successes": len(times_ms),
        "error_rate": 1.0 - len(times_ms) / samples,
        "median_ms": median_float(times_ms),
        "samples_ms": times_ms,
        "http_codes": codes,
    }


def slower(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Median latency or error rate clearly worse than the healthy reading."""
    if before.get("error_rate", 1.0) > HEALTHY_ERROR_RATE_MAX:
        return False
    if after["error_rate"] >= ERROR_RATE_MIN:
        return True
    old, new = before.get("median_ms"), after.get("median_ms")
    return (
        old is not None
        and new is not None
        and new >= old * SLOWDOWN_FACTOR
        and new - old >= SLOWDOWN_MIN_MS
    )


def stream(runtime: Any, sender: str, receiver_ip: str) -> dict[str, Any]:
    """Send up to ``STREAM_BYTES`` for at most ``STREAM_SEC``.

    Reports the rate and how much of the transfer the receiver's window held
    the sender back, read from the sender's own socket.
    """
    src = (
        "import socket,struct,time\n"
        f"s=socket.create_connection(({receiver_ip!r},{SINK_PORT}),timeout=5)\n"
        "s.settimeout(1.0); buf=b'x'*65536; sent=0; t0=time.monotonic()\n"
        f"while sent<{STREAM_BYTES} and time.monotonic()-t0<{STREAM_SEC}:\n"
        "  try: sent+=s.send(buf)\n"
        "  except socket.timeout: pass\n"
        "dt=time.monotonic()-t0\n"
        "i=s.getsockopt(socket.IPPROTO_TCP,socket.TCP_INFO,256)\n"
        f"busy,rwnd,sndbuf=struct.unpack_from('QQQ',i,{_TCP_INFO_LIMITS_OFFSET})\n"
        "s.close(); print('SENT',sent,dt,busy,rwnd,sndbuf)\n"
    )
    out = runtime.exec(
        sender, f"python3 -c {shlex.quote(src)} 2>&1", timeout=STREAM_SEC + 15
    )
    parts = out.split()
    if "SENT" not in parts or len(parts) < parts.index("SENT") + 6:
        return {"ok": False, "raw": out[-300:]}
    start = parts.index("SENT") + 1
    sent, seconds, busy_us, rwnd_us, sndbuf_us = (
        float(value) for value in parts[start : start + 5]
    )
    return {
        "ok": True,
        "bytes": int(sent),
        "seconds": round(seconds, 2),
        "bps": sent * 8.0 / seconds if seconds > 0 else None,
        "rwnd_limited_share": round(rwnd_us / busy_us, 3) if busy_us else None,
        "sndbuf_limited_share": round(sndbuf_us / busy_us, 3) if busy_us else None,
    }


def start_sink(runtime: Any, host: str, *, measure: bool = False) -> None:
    """(Re)start the draining sink on ``host`` and wait until it listens."""
    # Two calls: `pkill -f` in the same shell line as the sink's command line
    # matches that shell and kills it before the sink starts.
    runtime.exec(host, f"pkill -f '[s]ink-{SINK_PORT}' 2>/dev/null")
    runtime.exec(
        host,
        f"{HELPER} python3 -c {shlex.quote(_SINK_SRC)} {SINK_PORT} sink-{SINK_PORT} "
        f"{'measure' if measure else ''} </dev/null >/dev/null 2>&1 & "
        # Wait until it listens, so the first stream is not refused.
        f"for _ in $(seq 50); do ss -Hltn 'sport = :{SINK_PORT}' | grep -q . "
        "&& break; sleep 0.2; done",
        timeout=20,
    )


def receiver_snapshot(
    runtime: Any, sender: str, ip: str
) -> tuple[int | None, tuple[int, int] | None]:
    src = (
        "import socket\n"
        f"s=socket.create_connection(({ip!r},{SINK_PORT}),timeout=15)\n"
        "s.shutdown(socket.SHUT_WR)\n"
        "print(s.makefile().read())\n"
    )
    raw = exec_or_empty(runtime, sender, f"python3 -c {shlex.quote(src)}", timeout=35)
    match = re.search(r"^STALLED (\d+) (\d+)$", raw, re.MULTILINE)
    timing = (int(match[1]), int(match[2])) if match else None
    return tcp_ext_counters(raw, "DelayedACKs").get("DelayedACKs"), timing


def median_rwnd_share(streams: list[dict[str, Any]]) -> float | None:
    shares = [
        share for s in streams if (share := s.get("rwnd_limited_share")) is not None
    ]
    return median_float(shares) if len(shares) == len(streams) else None
