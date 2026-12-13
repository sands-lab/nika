"""Remote lab-host configuration from run config YAML."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from urllib.parse import urlparse

ENV_REMOTE_URL = "NIKA_REMOTE_URL"
ENV_REMOTE_SERVER = "NIKA_REMOTE_SERVER"
ENV_REMOTE_ARTIFACT_ROOT = "NIKA_REMOTE_ARTIFACT_ROOT"
# Shared secret of a lab host. Every request to its daemon except ``/health``
# carries it in ``REMOTE_TOKEN_HEADER``. Agent sandboxes get only allowlisted
# variables, and lab nodes do not inherit the daemon's environment.
ENV_REMOTE_TOKEN = "NIKA_REMOTE_TOKEN"
REMOTE_TOKEN_HEADER = "NIKA-Remote-Token"

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _env_truthy(name: str, default: str = "false") -> bool:
    return os.environ.get(name, default).strip().lower() in _TRUTHY


@dataclass(frozen=True)
class RemoteConfig:
    """Client-side remote dial settings."""

    enabled: bool
    url: str
    artifact_root: str
    # Lab-host gateway port -> port agents dial (e.g. a local forwarder).
    gateway_ports: dict[int, int] = field(default_factory=dict)
    # Host agents dial for the gateway when it differs from the daemon's host.
    gateway_host: str | None = None
    # The lab is thrown away after the trial: close without undeploying it.
    disposable_lab: bool = False
    # The lab host's token (``NIKA_REMOTE_TOKEN``, or a lab VM's own).
    token: str = field(default="", repr=False)

    # A disposable VM can only open a forwarder after its engine allocates a port.
    forward_gateway: Callable[[int], int] | None = None

    @property
    def base_url(self) -> str:
        return self.url.rstrip("/")

    @property
    def host(self) -> str:
        parsed = urlparse(self.url)
        if not parsed.hostname:
            raise ValueError(f"Remote URL must include a hostname: {self.url!r}")
        return parsed.hostname

    def gateway_url(self, port: int) -> str:
        """Build a routable MCP gateway URL for agents on the local host."""
        parsed = urlparse(self.url)
        scheme = parsed.scheme or "http"
        port = int(port)
        if self.forward_gateway is not None and port not in self.gateway_ports:
            self.gateway_ports[port] = self.forward_gateway(port)
        port = self.gateway_ports.get(port, port)
        return f"{scheme}://{self.gateway_host or self.host}:{port}"


# One trial at a time per process: benchmark trials run sequentially in-process
# or one per spawn worker. Process-wide (not a ContextVar) so helper threads such
# as the fault-presence watch see the same lab host.
_override: RemoteConfig | None = None
_override_lock = threading.Lock()


@contextmanager
def remote_override(config: RemoteConfig) -> Iterator[RemoteConfig]:
    """Route this process's lab operations to ``config`` instead of the run config."""
    global _override
    with _override_lock:
        if _override is not None:
            raise RuntimeError("A remote override is already active in this process.")
        _override = config
    try:
        yield config
    finally:
        with _override_lock:
            _override = None


def is_remote_server() -> bool:
    """True when this process is the lab-host remote daemon."""
    return _env_truthy(ENV_REMOTE_SERVER, "false")


def event_origin() -> dict[str, str]:
    """Extra field for log rows the lab-host daemon writes, so they can be told apart.

    The daemon and agent hosts can have different system clocks.
    See ``remote_clock_offset_sec``.
    """
    return {"origin": "remote"} if is_remote_server() else {}


def is_remote_enabled() -> bool:
    """True when local workflows should forward lab ops to a remote daemon.

    Always false inside ``nika remote serve`` so daemon handlers never recurse.
    """
    if is_remote_server():
        return False
    if _override is not None:
        return True
    try:
        from nika.run_config.loader import get_run_config

        remote = get_run_config().nika.remote
    except Exception:
        return False
    if not remote.enabled:
        return False
    return bool((remote.url or "").strip())


def load_remote_config() -> RemoteConfig:
    """Load remote client config from run config YAML (or the active override)."""
    if _override is not None and not is_remote_server():
        return _override
    from nika.run_config.loader import get_run_config

    remote = get_run_config().nika.remote
    url = (remote.url or "").strip()
    enabled = is_remote_enabled()
    if enabled and not url:
        raise ValueError(
            "nika.remote.enabled is true but nika.remote.url is empty. "
            "Set url in config/nika.yaml (e.g. http://<lab-host>:8700)."
        )
    return RemoteConfig(
        enabled=enabled,
        url=url or "http://127.0.0.1:8700",
        artifact_root=(remote.artifact_root or "").strip(),
        token=remote_token(),
    )


def remote_token() -> str:
    """The lab host's token from ``NIKA_REMOTE_TOKEN``, as the agent host sends it."""
    return os.environ.get(ENV_REMOTE_TOKEN, "").strip()


def daemon_token() -> str:
    """The token this lab host's daemon requires on every request but ``/health``.

    ``NIKA_REMOTE_TOKEN`` when set; otherwise a token generated on first use
    and kept in ``remote_token`` in the NIKA state folder.
    """
    token = remote_token()
    if token:
        return token
    import secrets

    from nika.config import STATE_DIR

    path = STATE_DIR / "remote_token"
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        token = ""
    if not token:
        path.parent.mkdir(parents=True, exist_ok=True)
        token = secrets.token_urlsafe(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token + "\n")
    return token
