"""Firecracker microVMs: process control, API, and the host side of vsock.

Every VM runs in its own directory. Its disk (``disk.img``) and vsock socket
(``vsock.sock``) are configured with paths relative to that directory, so a
snapshot restored by a Firecracker process started in another directory uses
that directory's files: copies of one snapshot never share a disk or socket.

Firecracker's vsock is "hybrid": the host side is a Unix socket on which a
client sends ``CONNECT <port>\\n`` and reads ``OK <n>\\n`` before the stream to
the guest port starts.
"""

from __future__ import annotations

import base64
import ctypes
import http.client
import json
import os
import signal
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from nika.utils.errors import NikaRuntimeError

DISK = "disk.img"
VSOCK = "vsock.sock"
API = "api.sock"
GUEST_CID = 3
EXEC_PORT = 9000  # nika-guest-exec in the base image
EXIT_MARK = b"\n__nika_exit="


class VmmError(NikaRuntimeError, RuntimeError):
    """A Firecracker API call or guest command failed."""


def firecracker_binary() -> str:
    """NIKA's Firecracker build (with its nested virtualization patch)."""
    from nika.firecracker.binary import ensure_firecracker

    return str(ensure_firecracker())


# sun_path holds 108 bytes; VM directories under a deep checkout exceed it.
_SUN_PATH_MAX = 100


@contextmanager
def unix_path(path: Path | str) -> Iterator[str]:
    """A name for ``path`` short enough to bind or connect a Unix socket.

    Long paths go through the directory's file descriptor
    (``/proc/self/fd/<n>/<name>``), which needs it open only meanwhile.
    """
    path = Path(path)
    if len(os.fsencode(path)) <= _SUN_PATH_MAX:
        yield str(path)
        return
    fd = os.open(path.parent, os.O_PATH | os.O_DIRECTORY)
    try:
        yield f"/proc/self/fd/{fd}/{path.name}"
    finally:
        os.close(fd)


class _UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        with unix_path(self._path) as name:
            self.sock.connect(name)


class Firecracker:
    """One Firecracker process serving the VM in ``run_dir``."""

    def __init__(self, run_dir: Path, binary: str) -> None:
        self.run_dir = Path(run_dir)
        self.binary = binary
        self._proc: subprocess.Popen[bytes] | None = None

    @property
    def pid_file(self) -> Path:
        return self.run_dir / "firecracker.pid"

    def is_alive(self) -> bool:
        if self._proc is not None:
            return self._proc.poll() is None
        pid = read_pid_file(self.pid_file)
        return pid is not None and pid_alive(pid)

    def start(self) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        for name in (API, VSOCK):
            (self.run_dir / name).unlink(missing_ok=True)
        proc = None
        published = False
        try:
            with open(self.run_dir / "console.log", "ab") as log:
                proc = subprocess.Popen(
                    [self.binary, "--api-sock", API, "--level", "Warning"],
                    cwd=self.run_dir,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,  # survives the trial worker's signals
                )
            write_pid_file(
                self.pid_file,
                proc,
                executable=self.binary,
                run_dir=self.run_dir,
            )
            published = True
            deadline = time.monotonic() + 10
            while not (self.run_dir / API).exists():
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise VmmError(
                        f"Firecracker did not start; see {self.run_dir}/console.log"
                    )
                time.sleep(0.01)
        except BaseException as error:
            if proc is not None:
                rollback_child(
                    proc,
                    self.pid_file,
                    self.binary,
                    error,
                    terminate_and_reap,
                    write_pid_file,
                    published,
                )
            raise
        self._proc = proc

    def api(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        timeout: float = 600,
    ) -> dict[str, Any]:
        conn = _UnixHTTP(str(self.run_dir / API), timeout)
        try:
            conn.request(
                method,
                path,
                json.dumps(body) if body is not None else None,
                {"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            data = resp.read().decode()
        finally:
            conn.close()
        if resp.status >= 300:
            raise VmmError(f"Firecracker {method} {path}: {resp.status} {data}")
        return json.loads(data) if data else {}

    def boot(
        self,
        *,
        kernel: str,
        initrd: str | None,
        boot_args: str,
        cpus: int,
        memory_mib: int,
        huge_pages: bool,
        free_page_reporting: bool = False,
    ) -> None:
        machine: dict[str, Any] = {"vcpu_count": cpus, "mem_size_mib": memory_mib}
        if huge_pages:
            machine["huge_pages"] = "2M"
        self.api("PUT", "/machine-config", machine)
        source: dict[str, Any] = {"kernel_image_path": kernel, "boot_args": boot_args}
        if initrd:
            source["initrd_path"] = initrd
        self.api("PUT", "/boot-source", source)
        self.api(
            "PUT",
            "/drives/rootfs",
            {
                "drive_id": "rootfs",
                "path_on_host": DISK,
                "is_root_device": False,
                "is_read_only": False,
            },
        )
        self.api("PUT", "/vsock", {"guest_cid": GUEST_CID, "uds_path": VSOCK})
        if free_page_reporting:
            # The guest reports free memory, which Firecracker drops: those pages
            # are zero in a snapshot and become holes in its memory file.
            self.api(
                "PUT",
                "/balloon",
                {"amount_mib": 0, "deflate_on_oom": False, "free_page_reporting": True},
            )
        self.api("PUT", "/actions", {"action_type": "InstanceStart"})

    def snapshot(self, state: str, memory: str) -> None:
        """Pause and write a full snapshot (paths relative to the run dir)."""
        self.api("PATCH", "/vm", {"state": "Paused"})
        self.api(
            "PUT",
            "/snapshot/create",
            {"snapshot_type": "Full", "snapshot_path": state, "mem_file_path": memory},
            # Writes all VM memory (up to tens of GiB); parallel builds share
            # the disk, so this can take far longer than other API calls.
            timeout=3600,
        )

    def load(self, *, state: Path, memory: Path, uffd_socket: Path | None) -> None:
        backend = (
            # Relative to the run directory (Firecracker's cwd): an absolute
            # path can exceed the 108-byte limit of a Unix socket name.
            {
                "backend_type": "Uffd",
                "backend_path": os.path.relpath(uffd_socket, self.run_dir),
            }
            if uffd_socket
            else {"backend_type": "File", "backend_path": str(memory)}
        )
        self.api(
            "PUT",
            "/snapshot/load",
            {"snapshot_path": str(state), "mem_backend": backend, "resume_vm": True},
        )

    def kill(self) -> None:
        if self._proc is not None:
            if not terminate_and_reap(self._proc, force=True):
                raise VmmError(f"Child exit unconfirmed, retaining {self.pid_file}")
            self._proc = None
            self.pid_file.unlink(missing_ok=True)
            return
        kill_pid_file(self.pid_file)


def _process_start(pid: int) -> str | None:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def _read_proc_cmdline(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    return [part.decode(errors="replace") for part in raw.split(b"\x00") if part]


def _read_proc_cwd(pid: int) -> Path | None:
    try:
        return Path(os.readlink(f"/proc/{pid}/cwd")).resolve(strict=False)
    except OSError:
        return None


def _read_proc_exe(pid: int) -> Path | None:
    try:
        target = os.readlink(f"/proc/{pid}/exe")
    except OSError:
        return None
    if target.endswith(" (deleted)"):
        target = target[: -len(" (deleted)")]
    return Path(target).resolve(strict=False)


def _normalized_executable(executable: str) -> str:
    if os.path.isabs(executable) or os.sep in executable:
        return os.path.realpath(executable)
    return executable


def terminate_and_reap(proc: subprocess.Popen[Any], *, force: bool = False) -> bool:
    """Terminate (or SIGKILL when ``force``) and reap a specific child process."""
    if proc.poll() is None:
        if not force:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=1.0)
                return True
            except subprocess.TimeoutExpired:
                pass
        if proc.poll() is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
    try:
        proc.wait(timeout=5.0)
        return True
    except subprocess.TimeoutExpired:
        return False


def rollback_child(
    proc: subprocess.Popen[Any],
    path: Path,
    executable: str,
    error: BaseException,
    reap: Callable[..., bool],
    publish: Callable[..., None],
    published: bool,
) -> bool:
    try:
        if reap(proc):
            path.unlink(missing_ok=True)
            return True
    except Exception as cleanup:  # noqa: BLE001 - preserve the startup error
        error.add_note(f"Child cleanup failed: {cleanup}")
    error.unconfirmed_children = True  # type: ignore[attr-defined]
    error.add_note(f"Child exit unconfirmed, retaining {path}")
    if not published:
        try:
            publish(path, proc, executable=executable, run_dir=path.parent)
        except Exception as cleanup:  # noqa: BLE001 - preserve the startup error
            error.add_note(f"Could not preserve PID {proc.pid}: {cleanup}")
            try:
                (path.parent / "unconfirmed-child").write_text(str(proc.pid))
            except OSError as marker_error:
                error.add_note(f"Could not mark recovery directory: {marker_error}")
    return False


def write_pid_file(
    path: Path, proc: subprocess.Popen[Any], *, executable: str, run_dir: Path
) -> None:
    """Atomically publish a detached child's PID and process identity metadata."""
    payload = {
        "pid": proc.pid,
        "process_start": _process_start(proc.pid),
        "executable": _normalized_executable(executable),
        "run_dir": str(Path(run_dir).resolve(strict=False)),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
            fh.flush()
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_pid_record(path: Path) -> dict[str, Any] | None:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text:
        return None
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        pid = data.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return None
        return data
    try:
        pid = int(text)
    except ValueError:
        return None
    if pid <= 0:
        return None
    return {"pid": pid, "legacy": True}


def read_pid_file(path: Path) -> int | None:
    """Return the PID recorded in ``path`` (JSON metadata or legacy integer)."""
    record = _read_pid_record(path)
    return int(record["pid"]) if record is not None else None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _argv_references_dir(argv: list[str], expected_dir: Path) -> bool:
    for token in argv:
        candidates = [token]
        if "=" in token:
            candidates.append(token.split("=", 1)[1])
        for cand in candidates:
            if not cand or not os.path.isabs(cand):
                continue
            cand_path = Path(cand).resolve(strict=False)
            if cand_path == expected_dir or expected_dir in cand_path.parents:
                return True
    return False


def _matches_executable(
    record: dict[str, Any],
    proc_exe: Path | None,
    argv: list[str],
    pid_file_name: str,
) -> bool:
    expected_exe = record.get("executable")
    if expected_exe is not None:
        if not isinstance(expected_exe, str) or not expected_exe:
            return False
        if os.path.isabs(expected_exe):
            exp_path = Path(expected_exe).resolve(strict=False)
            if proc_exe is not None and proc_exe == exp_path:
                return True
            if (
                argv
                and os.path.isabs(argv[0])
                and Path(argv[0]).resolve(strict=False) == exp_path
            ):
                return True
            return False
        if proc_exe is not None and proc_exe.name == expected_exe:
            return True
        return bool(argv and Path(argv[0]).name == expected_exe)
    # Legacy plain-integer PID files have no recorded executable; be conservative.
    if pid_file_name == "firecracker.pid":
        exe_name = proc_exe.name if proc_exe is not None else ""
        argv0_name = Path(argv[0]).name if argv else ""
        return "firecracker" in exe_name or "firecracker" in argv0_name
    if pid_file_name == "uffd.pid":
        return "nika.firecracker.uffd" in argv
    return True


def _matches_pid_record(
    pid: int, record: dict[str, Any], default_run_dir: Path, pid_file_name: str
) -> bool:
    expected_start = record.get("process_start")
    if expected_start is not None and _process_start(pid) != str(expected_start):
        return False
    cwd = _read_proc_cwd(pid)
    argv = _read_proc_cmdline(pid)
    if cwd is None and argv is None:
        return False
    argv_list = argv or []
    proc_exe = _read_proc_exe(pid)
    if not _matches_executable(record, proc_exe, argv_list, pid_file_name):
        return False
    expected_dir = Path(str(record.get("run_dir") or default_run_dir)).resolve(
        strict=False
    )
    if expected_dir != default_run_dir.resolve():
        return False
    cwd_matches = cwd is not None and cwd == expected_dir
    return cwd_matches or _argv_references_dir(argv_list, expected_dir)


def _pid_reused(pid: int, record: dict[str, Any], path: Path) -> bool:
    """True when the recorded process ended and *pid* now names another one."""
    recorded = record.get("process_start")
    if recorded is not None:
        started = _process_start(pid)
        return started is not None and started != str(recorded)
    # Legacy files hold only the PID. Judge by a readable command line.
    return _read_proc_cmdline(pid) is not None and not _matches_pid_record(
        pid, record, path.parent, path.name
    )


def _send_sigkill_verified(
    pid: int, record: dict[str, Any], default_run_dir: Path, pid_file_name: str
) -> bool:
    if not _matches_pid_record(pid, record, default_run_dir, pid_file_name):
        return False
    libc = ctypes.CDLL(None, use_errno=True)
    if hasattr(libc, "pidfd_open") and hasattr(libc, "pidfd_send_signal"):
        libc.pidfd_open.argtypes = [ctypes.c_int, ctypes.c_uint]
        libc.pidfd_send_signal.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        descriptor = libc.pidfd_open(pid, 0)
        if descriptor >= 0:
            try:
                if not _matches_pid_record(pid, record, default_run_dir, pid_file_name):
                    return False
                if libc.pidfd_send_signal(descriptor, signal.SIGKILL, None, 0) < 0:
                    return False
                return True
            finally:
                os.close(descriptor)
    return False


def kill_pid_file(path: Path) -> str:
    """SIGKILL the VM or page server whose pid ``path`` holds, if it is still ours.

    A pid file can outlive its process (a crash, a reboot); the pid may then
    belong to another process, so process start identity, expected executable,
    and exact normalized path boundaries are verified before signaling.
    """
    record = _read_pid_record(path)
    if record is None:
        try:
            path.lstat()
        except FileNotFoundError:
            return "gone"
        except OSError:
            return "uncertain"
        return "uncertain"
    pid = int(record["pid"])
    if not pid_alive(pid) or _pid_reused(pid, record, path):
        return "gone"
    if not _send_sigkill_verified(pid, record, path.parent, path.name):
        return "uncertain" if pid_alive(pid) else "gone"
    for _ in range(100):
        try:
            if os.waitpid(pid, os.WNOHANG)[0] == pid:
                return "stopped"
        except ChildProcessError:
            pass
        if not pid_alive(pid):
            return "stopped"
        time.sleep(0.02)
    return "uncertain"


def connect_vsock(uds: Path, port: int, *, timeout: float = 10.0) -> socket.socket:
    """Return a stream connected to guest ``port`` through Firecracker's vsock."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        with unix_path(uds) as name:
            sock.connect(name)
        sock.sendall(f"CONNECT {port}\n".encode())
        line = b""
        while not line.endswith(b"\n"):
            chunk = sock.recv(1)
            if not chunk:
                raise ConnectionError(f"vsock {uds}:{port} closed during handshake")
            line += chunk
        if not line.startswith(b"OK"):
            raise ConnectionError(f"vsock {uds}:{port} refused: {line!r}")
        sock.settimeout(None)
    except BaseException:
        sock.close()
        raise
    return sock


def http_ok(uds: Path, port: int, path: str = "/health") -> bool:
    try:
        with connect_vsock(uds, port, timeout=3.0) as sock:
            sock.settimeout(3.0)
            sock.sendall(f"GET {path} HTTP/1.0\r\n\r\n".encode())
            return sock.recv(16).startswith(b"HTTP/1.1 200")
    except OSError:
        return False


def wait_http_ok(uds: Path, port: int, *, timeout: float = 300.0, alive=None) -> None:
    """Wait for HTTP 200; stop early once ``alive()`` reports the VM gone."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if http_ok(uds, port):
            return
        if alive is not None and not alive():
            raise VmmError(
                f"VM in {uds.parent} stopped before vsock port {port} answered"
            )
        time.sleep(0.05)
    raise TimeoutError(f"no HTTP 200 on vsock {uds}:{port} within {timeout:.0f}s")


def guest_exec(
    uds: Path, script: str, *, stdin: bytes = b"", timeout: float = 1800
) -> str:
    """Run ``script`` with bash as root in the guest; return its output.

    The base image's ``nika-guest-exec`` reads a base64 line (the script), a
    byte-count line and that many bytes of stdin, and ends the output with the
    exit status. The stdin length is sent up front because Firecracker's vsock
    drops a half-closed connection.
    """
    sock = connect_vsock(uds, EXEC_PORT)
    try:
        sock.settimeout(timeout)
        sock.sendall(
            base64.b64encode(script.encode()) + f"\n{len(stdin)}\n".encode() + stdin
        )
        out = bytearray()
        while chunk := sock.recv(1 << 16):
            out += chunk
    finally:
        sock.close()
    body, sep, tail = bytes(out).rpartition(EXIT_MARK)
    status = tail.split(b"\n", 1)[
        0
    ].strip()  # late output of background jobs may follow
    if not sep or not status.isdigit():
        raise VmmError(f"guest command ended without a status: {script[:80]!r}")
    if int(status) != 0:
        raise VmmError(
            f"guest command failed ({status.decode()}): {script[:80]!r}\n"
            f"{body.decode(errors='replace')[-2000:]}"
        )
    return body.decode(errors="replace")


def _pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while data := src.recv(1 << 16):
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for sock in (src, dst):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class _SocketServer:
    """Track accepted sockets and connection workers through shutdown."""

    _server: socket.socket
    port: int

    def _start(self, name: str) -> None:
        self._closed = threading.Event()
        self._lock = threading.Lock()
        self._sockets: set[socket.socket] = set()
        self._workers: set[threading.Thread] = set()
        self._accept_thread = threading.Thread(
            target=self._serve, name=name, daemon=True
        )
        try:
            self._accept_thread.start()
        except RuntimeError:
            self._server.close()
            raise

    @staticmethod
    def _close_socket(sock: socket.socket) -> None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _register_socket(self, sock: socket.socket) -> bool:
        with self._lock:
            if self._closed.is_set():
                return False
            self._sockets.add(sock)
            return True

    def _unregister_and_close(self, sock: socket.socket) -> None:
        with self._lock:
            self._sockets.discard(sock)
        self._close_socket(sock)

    def _serve(self) -> None:
        while not self._closed.is_set():
            try:
                client, _ = self._server.accept()
            except OSError:
                return
            if self._closed.is_set():
                self._close_socket(client)
                return
            worker = threading.Thread(
                target=self._tunnel,
                args=(client,),
                name=f"{self._accept_thread.name}-client",
                daemon=True,
            )
            with self._lock:
                if self._closed.is_set():
                    self._close_socket(client)
                    return
                self._sockets.add(client)
                self._workers.add(worker)
                try:
                    worker.start()
                except RuntimeError:
                    self._workers.discard(worker)
                    self._sockets.discard(client)
                    self._close_socket(client)

    def _tunnel(self, client: socket.socket) -> None:
        raise NotImplementedError

    def _wake_listener(self) -> None:
        pass

    def close(self, *, timeout: float = 5.0) -> None:
        with self._lock:
            self._closed.set()
            sockets = list(self._sockets)
            self._sockets.clear()
            workers = list(self._workers)
        try:
            self._server.shutdown(socket.SHUT_RDWR)
        except OSError:
            self._wake_listener()
        self._server.close()
        for sock in sockets:
            self._close_socket(sock)
        deadline = time.monotonic() + timeout
        self._accept_thread.join(timeout=max(0.0, deadline - time.monotonic()))
        for worker in workers:
            if worker.ident is not None:
                worker.join(timeout=max(0.0, deadline - time.monotonic()))
        if self._accept_thread.is_alive() or any(
            worker.is_alive() for worker in workers
        ):
            raise TimeoutError("Proxy workers still running")


class VsockForwarder(_SocketServer):
    """Forward a local TCP port to guest ``port`` until closed."""

    def __init__(self, uds: Path, port: int, *, host: str = "127.0.0.1") -> None:
        self._uds = uds
        self._port = port
        self._server = socket.create_server((host, 0))
        self.port: int = self._server.getsockname()[1]
        self._start(f"vsock-fwd-{port}")

    def _tunnel(self, client: socket.socket) -> None:
        upstream = None
        try:
            # Nothing reaches the guest before the handshake succeeds.
            deadline = time.monotonic() + 60
            while not self._closed.is_set():
                try:
                    upstream = connect_vsock(self._uds, self._port, timeout=2)
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        print(
                            f"[firecracker] vsock {self._uds}:{self._port}: {exc}",
                            flush=True,
                        )
                        return
                    self._closed.wait(1)
            if upstream is None or not self._register_socket(upstream):
                return
            # The tracked worker owns the reverse pipe until both finish.
            reverse = threading.Thread(
                target=_pipe, args=(upstream, client), daemon=True
            )
            reverse.start()
            _pipe(client, upstream)
            reverse.join()
        finally:
            self._unregister_and_close(client)
            if upstream is not None:
                self._unregister_and_close(upstream)
            with self._lock:
                self._workers.discard(threading.current_thread())


_MAX_HEADER_BYTES = 64 * 1024


class HostProxy(_SocketServer):
    """Build proxy for HTTP GET, HEAD and HTTPS CONNECT that the guest reaches over vsock (guest -> host, ``port``).

    Firecracker connects a guest's connection to host CID 2 ``port`` to the
    Unix socket ``<vsock.sock>_<port>`` in the VM's directory. Used while
    building lab images, which have no network of their own.
    """

    _MAX_DNS_LOOKUPS = 16
    _dns_slots = threading.BoundedSemaphore(_MAX_DNS_LOOKUPS)

    def __init__(
        self, run_dir: Path, port: int, *, header_timeout: float = 30.0
    ) -> None:
        self.port = port
        self._header_timeout = header_timeout
        self._path = run_dir / f"{VSOCK}_{port}"
        self._path.unlink(missing_ok=True)
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            with unix_path(self._path) as name:
                self._server.bind(name)
            self._server.listen(64)
        except BaseException:
            self._server.close()
            self._path.unlink(missing_ok=True)
            raise
        try:
            self._start(f"vsock-proxy-{port}")
        except RuntimeError:
            self._path.unlink(missing_ok=True)
            raise

    def _tunnel(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            head = b""
            deadline = time.monotonic() + self._header_timeout
            while b"\r\n\r\n" not in head:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._closed.is_set():
                    return
                client.settimeout(remaining)
                chunk = client.recv(4096)
                if not chunk:
                    return
                head += chunk
                if len(head) > _MAX_HEADER_BYTES:
                    return
            client.settimeout(None)
            if self._closed.is_set():
                return
            request, _, rest = head.partition(b"\r\n\r\n")
            method, target, _ = request.split(b"\r\n", 1)[0].decode().split(" ", 2)
            if method == "CONNECT":
                host, _, port = target.rpartition(":")
                reply = b"HTTP/1.1 200 Connection Established\r\n\r\n"
            elif method in {"GET", "HEAD"} and target.startswith("http://"):
                # Package managers in the engine's Docker builds also fetch
                # plain HTTP repositories through this build-only proxy.
                url = urlsplit(target)
                host, port = url.hostname, url.port or 80
                if not host:
                    raise ValueError("missing proxy host")
                path = url._replace(scheme="", netloc="").geturl() or "/"
                rest = (
                    request.replace(target.encode(), path.encode(), 1)
                    + b"\r\n\r\n"
                    + rest
                )
                reply = b""
            else:
                client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                return
            for family, kind, proto, _, address in self._resolve(host, int(port)):
                if self._closed.is_set():
                    return
                upstream = socket.socket(family, kind, proto)
                if not self._register_socket(upstream):
                    return
                try:
                    upstream.settimeout(30)
                    upstream.connect(address)
                    upstream.settimeout(None)
                    break
                except OSError:
                    self._unregister_and_close(upstream)
                    if self._closed.is_set():
                        return
            else:
                return
            if reply:
                client.sendall(reply)
            if rest:
                upstream.sendall(rest)
            t1 = threading.Thread(target=_pipe, args=(client, upstream), daemon=True)
            t2 = threading.Thread(target=_pipe, args=(upstream, client), daemon=True)
            t1.start()
            t2.start()
            t1.join()
            t2.join()
        except (OSError, ValueError):
            return
        finally:
            self._unregister_and_close(client)
            if upstream is not None:
                self._unregister_and_close(upstream)
            with self._lock:
                self._workers.discard(threading.current_thread())

    def _resolve(self, host: str, port: int) -> list:
        # libc resolution cannot be interrupted by closing the client socket.
        ready = threading.Event()
        answers = []

        def resolve():
            try:
                answers.extend(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
            except OSError:
                pass
            finally:
                self._dns_slots.release()
                ready.set()

        if not self._dns_slots.acquire(blocking=False):
            return []
        try:
            threading.Thread(target=resolve, daemon=True).start()
        except BaseException:
            self._dns_slots.release()
            raise
        deadline = time.monotonic() + 5
        while not ready.wait(0.01):
            if self._closed.is_set() or time.monotonic() >= deadline:
                return []
        return [] if self._closed.is_set() else answers

    def guest_env(self) -> str:
        """Shell prefix that bridges the guest's 127.0.0.1:<port> to the proxy."""
        return (
            f"socat TCP-LISTEN:{self.port},bind=127.0.0.1,fork,reuseaddr "
            f"VSOCK-CONNECT:2:{self.port} 2>/dev/null & proxy=$!; "
            "trap 'kill $proxy; wait $proxy' EXIT; "
            f"export HTTPS_PROXY=http://127.0.0.1:{self.port} "
            f"HTTP_PROXY=http://127.0.0.1:{self.port}; "
        )

    def _wake_listener(self) -> None:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as wake:
                wake.settimeout(0.5)
                with unix_path(self._path) as name:
                    wake.connect(name)
        except OSError:
            pass

    def close(self, *, timeout: float = 5.0) -> None:
        try:
            super().close(timeout=timeout)
        finally:
            self._path.unlink(missing_ok=True)
