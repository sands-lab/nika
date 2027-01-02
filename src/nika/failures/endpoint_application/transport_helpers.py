"""Archive-job CPU contention helpers, oracle steps, and static HTTP server template."""

from __future__ import annotations

import json
import re
import time
from typing import TYPE_CHECKING, Any

from nika.config import pkg_path
from nika.failures.support.oracle import Check, OracleStep, shell

if TYPE_CHECKING:
    from nika.runtime.base import LabRuntime

# The competing workload is the local archive batch campus_lan hosts already
# carry (gzip workers over a snapshot corpus), so the agent has to find and
# attribute a busy maintenance job rather than read a stress tool from ``ps``.
_ARCHIVE_JOB = "/usr/local/bin/archive-job.py"
_ARCHIVE_CONFIG = "/etc/archive-job.json"
_ARCHIVE_DATA = "/dev/shm/archive-job"
_ARCHIVE_LOG = "/var/log/archive-job.log"
_ARCHIVE_MAX_WORKERS = 16
# Under a 0.05-CPU sender quota, three CPU-bound gzip workers keep the cgroup
# saturated (well above the oracle's >=2 worker check) while leaving responsive
# scheduler slots for small-object, oracle, and inspection probes.
_SENDER_MAX_ARCHIVE_WORKERS = 3

# CPU share of the contended receiver. The archive workers and the download
# split it, which roughly halves the download rate, while a command run on the
# node still finishes in under half a minute.
_RECEIVER_CPU_QUOTA = 0.05

_DOCROOT = "/var/www"
_SMALL_OBJECT = f"{_DOCROOT}/small.bin"
_LARGE_OBJECT = f"{_DOCROOT}/large.bin"
# 1 MiB clears TCP slow start even over 80 ms WAN links while keeping baseline
# and recovery downloads under ~10 s and CPU-bound below the 4 Mbps WAN share.
_LARGE_OBJECT_MB = 1
# Neutral operator-style names: agents can list processes and files on the node.
_CPU_HTTP_SERVER = "/usr/local/bin/static-httpd.py"
_CPU_HTTP_LOG = "/var/log/static-httpd.log"

# Injected large-object performance vs baseline (either gate may pass).
# Target: unmistakable multi-x slowdown (order-of-magnitude class symptom).
_TIME_MIN_RATIO = 5.0
_MAX_LOSS_PERCENT = 5.0
_RECOVER_THROUGHPUT_MIN_RATIO = 0.70

# CPU-sensitive static file server: heavy per-chunk hashing so competing
# stress-ng under a tight CFS quota produces multi-x HTTP slowdown. The source
# is written into the node, so it carries no comments naming the fault.
_CPU_HTTP_SERVER_SRC = f'''#!/usr/bin/env python3
"""Static file server with per-block integrity hashing."""
from __future__ import annotations

import hashlib
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DOCROOT = "{_DOCROOT}"
ROUNDS_PER_4K_SMALL = 2
ROUNDS_PER_4K_LARGE = 1600
LARGE_THRESHOLD = 1024 * 1024
CHUNK_SIZE = 4 * 1024
DISCONNECT_CHECK_EVERY = 32

_SMALL_COND = threading.Condition()
_ACTIVE_SMALL = 0
_BULK_LOCK = threading.Lock()
_THREAD_TICKET = threading.local()


def _begin_small() -> None:
    global _ACTIVE_SMALL
    with _SMALL_COND:
        _ACTIVE_SMALL += 1


def _end_small() -> None:
    global _ACTIVE_SMALL
    with _SMALL_COND:
        _ACTIVE_SMALL -= 1
        if _ACTIVE_SMALL == 0:
            _SMALL_COND.notify_all()


class _PriorityTicket:
    def __init__(self) -> None:
        self._released = False
        _begin_small()

    def release(self) -> None:
        if not self._released:
            self._released = True
            _end_small()


def _release_priority() -> None:
    ticket = getattr(_THREAD_TICKET, "ticket", None)
    if ticket is not None:
        ticket.release()


class Handler(BaseHTTPRequestHandler):
    def _peer_closed(self) -> bool:
        try:
            return self.connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b""
        except BlockingIOError:
            return False
        except OSError:
            return True

    def _serve_small(self, path: str, size: int) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with open(path, "rb") as fh:
            while True:
                block = fh.read(CHUNK_SIZE)
                if not block:
                    return
                digest = b""
                for _ in range(ROUNDS_PER_4K_SMALL):
                    digest = hashlib.sha512(block + digest).digest()
                try:
                    self.wfile.write(block)
                except (BrokenPipeError, ConnectionResetError):
                    return

    def _serve_large(self, path: str, size: int) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.end_headers()
        _release_priority()
        with open(path, "rb") as fh:
            while True:
                block = fh.read(CHUNK_SIZE)
                if not block:
                    return
                digest = b""
                for base in range(0, ROUNDS_PER_4K_LARGE, DISCONNECT_CHECK_EVERY):
                    if self._peer_closed():
                        return
                    if _ACTIVE_SMALL > 0:
                        with _SMALL_COND:
                            while _ACTIVE_SMALL > 0:
                                _SMALL_COND.wait(timeout=1.0)
                                if self._peer_closed():
                                    return
                    with _BULK_LOCK:
                        end = min(base + DISCONNECT_CHECK_EVERY, ROUNDS_PER_4K_LARGE)
                        for _ in range(base, end):
                            digest = hashlib.sha512(block + digest).digest()
                    time.sleep(0)
                try:
                    self.wfile.write(block)
                except (BrokenPipeError, ConnectionResetError):
                    return

    def do_GET(self) -> None:  # noqa: N802
        rel = self.path.split("?", 1)[0]
        if rel in ("", "/"):
            if not os.path.isfile(DOCROOT + "/index.html"):
                names = sorted(os.listdir(DOCROOT))
                body = "".join(f'<a href="{{n}}">{{n}}</a>\\n' for n in names).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            rel = "/index.html"
        path = os.path.normpath(DOCROOT + rel)
        if not path.startswith(DOCROOT) or not os.path.isfile(path):
            self.send_error(404)
            return
        size = os.path.getsize(path)
        if size >= LARGE_THRESHOLD:
            self._serve_large(path, size)
        else:
            self._serve_small(path, size)

    def log_message(self, fmt: str, *args) -> None:
        return


class _Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def _run_request(self, request, client_address, ticket: _PriorityTicket) -> None:
        _THREAD_TICKET.ticket = ticket
        try:
            self.process_request_thread(request, client_address)
        finally:
            ticket.release()
            _THREAD_TICKET.ticket = None

    def process_request(self, request, client_address) -> None:
        ticket = _PriorityTicket()
        try:
            thread = threading.Thread(
                target=self._run_request,
                args=(request, client_address, ticket),
                daemon=True,
            )
            thread.start()
        except BaseException:
            ticket.release()
            raise


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 80
    _Server(("0.0.0.0", port), Handler).serve_forever()
'''


def _stage_archive_job(runtime: Any, host: str, workers: int) -> dict[str, Any]:
    """Install the archive batch on ``host`` (if absent) sized to ``workers``.

    Returns what recovery needs to put the node back: the files this call
    created and the previous worker configuration.
    """
    present = runtime.exec(
        host, f"ls {_ARCHIVE_JOB} {_ARCHIVE_CONFIG} 2>/dev/null; true", timeout=15
    )
    created: list[str] = []
    if _ARCHIVE_JOB not in present:
        source = pkg_path("net_env/utils/kathara/archive_job.py").read_text()
        runtime.write_file(host, _ARCHIVE_JOB, source)
        created.append(_ARCHIVE_JOB)
    config = None
    if _ARCHIVE_CONFIG in present:
        config = runtime.exec(host, f"cat {_ARCHIVE_CONFIG}", timeout=15)
    else:
        created.append(_ARCHIVE_CONFIG)
    runtime.write_file(
        host,
        _ARCHIVE_CONFIG,
        json.dumps({"workers": max(1, min(_ARCHIVE_MAX_WORKERS, workers))}) + "\n",
    )
    runtime.exec(
        host,
        f"test -s {_ARCHIVE_DATA}/input.dat || python3 {_ARCHIVE_JOB} prepare",
        timeout=60,
    )
    return {"created": created, "config": config}


def _launch_archive_job(runtime: Any, host: str) -> None:
    """Start the batch without waiting inside a CPU-starved container."""
    runtime.exec(
        host,
        f"nohup setsid python3 {_ARCHIVE_JOB} run --duration 0 "
        f"</dev/null >>{_ARCHIVE_LOG} 2>&1 &",
        timeout=15,
    )


def _archive_driver_running(commands: list[str]) -> bool:
    """After launch the driver outlives gzip workers and exits on worker failure.

    Docker can list PIDs before the workers turn over and read their commands
    afterwards, leaving a healthy batch with no visible workers.
    """
    return any(f"{_ARCHIVE_JOB} run" in cmd for cmd in commands)


def _archive_job_running(commands: list[str]) -> bool:
    """Whether the batch driver and at least one gzip worker are running."""
    return _archive_driver_running(commands) and any(
        cmd.split()[:1] == ["gzip"] for cmd in commands
    )


def _remove_archive_job(runtime: Any, host: str, staged: dict[str, Any]) -> None:
    """Stop the batch and restore the files staged by ``_stage_archive_job``."""
    runtime.exec(
        host,
        f"python3 {_ARCHIVE_JOB} stop 2>/dev/null; "
        "pkill -f '[a]rchive-job.py run' 2>/dev/null; true",
        timeout=30,
    )
    if staged.get("config") is not None:
        runtime.write_file(host, _ARCHIVE_CONFIG, staged["config"])
    if staged.get("created"):
        paths = " ".join(staged["created"])
        runtime.exec(
            host, f"rm -rf {paths} {_ARCHIVE_DATA} {_ARCHIVE_LOG} /run/archive-job.pid"
        )


def _gzip_workers(output: str) -> int:
    return len(re.findall(r"^\s*\S+\s+[0-9.]+\s+gzip\b", output, re.MULTILINE))


def _cpu_throttled(output: str) -> bool:
    """cgroup ``cpu.max`` grants under a quarter CPU and the group was throttled."""
    quota = re.search(r"^(\d+)\s+(\d+)$", output, re.MULTILINE)
    throttled = re.search(r"^nr_throttled\s+(\d+)", output, re.MULTILINE)
    return (
        quota is not None
        and int(quota.group(1)) / int(quota.group(2)) < 0.25
        and throttled is not None
        and int(throttled.group(1)) > 0
    )


def _cpu_contention_steps(host: str, *, quota_evidence: bool) -> list[OracleStep]:
    """Competing CPU-bound processes and CFS throttling on ``host``.

    A starved container answers ``exec`` slowly, so the reads get long
    timeouts and retries.
    """
    return [
        shell(
            host,
            "ps -eo stat,pcpu,comm,args --sort=-pcpu | head -25",
            f"List the busiest processes on {host}.",
            Check(
                "two or more CPU-bound gzip workers run on the node",
                lambda out: _gzip_workers(out) >= 2,
            ),
            evidence=True,
            timeout=60,
            attempts=3,
        ),
        shell(
            host,
            "cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpu.stat 2>&1 | head -12",
            f"Read the CPU allowance and throttling counters of {host}.",
            Check(
                "the node's cgroup gets under a quarter CPU and is being throttled",
                _cpu_throttled,
            ),
            evidence=quota_evidence,
            timeout=60,
            attempts=3,
        ),
    ]


def _download_probe(client: str, url: str, purpose: str) -> OracleStep:
    return shell(
        client,
        "curl -s -o /dev/null --max-time 90 -w 'code=%{http_code} "
        f"speed=%{{speed_download}} time=%{{time_total}}\\n' {url}",
        purpose,
        timeout=100,
    )


def stage_http_objects(runtime: LabRuntime, host: str, port: int) -> None:
    """Start the sender HTTP server and wait for the small probe object."""
    # Always (re)write probe objects so a pre-existing tiny large.bin cannot
    # skip hashing (ROUNDS_PER_4K_LARGE only applies above 1 MiB).
    runtime.exec(
        host,
        (
            f"mkdir -p {_DOCROOT} && "
            f"dd if=/dev/zero of={_SMALL_OBJECT} bs=1024 count=16 "
            f"status=none 2>/dev/null || true; "
            f"dd if=/dev/zero of={_LARGE_OBJECT} bs=1M count={_LARGE_OBJECT_MB} "
            f"status=none 2>/dev/null || true"
        ),
        timeout=120,
    )
    runtime.write_file(host, _CPU_HTTP_SERVER, _CPU_HTTP_SERVER_SRC)
    # Free the target port without stopping unrelated :80/:443 services (such as
    # campus_lan nginx) when serving on an alternate port. Bracket pkill patterns
    # avoid matching the Kathara/docker exec shell argv.
    stop_cmds = [
        f"pkill -f '[p]ython3 {_CPU_HTTP_SERVER} {port}\\b' 2>/dev/null || true"
    ]
    if port == 80:
        # web_server.service has Restart=always, so it must be stopped via systemd.
        # Only call systemctl while it runs: under a tight quota it outlives this
        # exec and its trailing pkill would kill the new server.
        stop_cmds = [
            "pgrep -f '[w]eb_server.py' >/dev/null && "
            "systemctl stop web_server 2>/dev/null",
            "nginx -s stop 2>/dev/null || true",
            "killall -9 nginx 2>/dev/null || true",
            "pkill -x nginx 2>/dev/null || true",
            f"pkill -f '[p]ython3 {_CPU_HTTP_SERVER}' 2>/dev/null || true",
            "pkill -f '[p]ython3 -m http.server' 2>/dev/null || true",
        ]
    runtime.exec(
        host,
        "; ".join(stop_cmds) + "; sleep 0.3",
        timeout=15,
    )
    start_out = runtime.exec(
        host,
        (
            f"nohup python3 {_CPU_HTTP_SERVER} {port} </dev/null "
            f">{_CPU_HTTP_LOG} 2>&1 & echo START:$!"
        ),
        timeout=15,
    )
    deadline = time.time() + 90.0
    probe = ""
    while time.time() < deadline:
        time.sleep(0.5)
        probe = runtime.exec(
            host,
            "curl -s -o /dev/null -w '%{http_code}' --max-time 8 "
            f"http://127.0.0.1:{port}/small.bin || true",
            timeout=45,
        ).strip()
        if probe in {"200", "206"}:
            break
    if probe not in {"200", "206"}:
        log = runtime.exec(
            host,
            f"echo LOG; cat {_CPU_HTTP_LOG} 2>/dev/null || true; "
            "echo PS; ps aux 2>/dev/null | head -n 30 || true; "
            f"python3 -m py_compile {_CPU_HTTP_SERVER}; echo COMPILE:$?",
            timeout=30,
        )
        raise RuntimeError(
            f"CPU-sensitive HTTP server failed to serve on {host}: "
            f"http_code={probe!r} start_out={start_out!r} diag={log!r}"
        )
