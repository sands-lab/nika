"""Docker container lifecycle helpers shared by lab runtime backends."""

from __future__ import annotations

import threading
from typing import Any

_client: Any = None
_client_lock = threading.Lock()
_pool_patch_lock = threading.Lock()

# Privileged netns helpers must not sit on the shared host if netlink blocks.
_HELPER_WAIT_SEC = 60.0
_HELPER_STOP_SEC = 10


def patch_closed_pool_return() -> None:
    """Handle urllib3's closed-pool logging race after a connection is discarded."""
    from functools import wraps

    from urllib3.connectionpool import HTTPConnectionPool

    with _pool_patch_lock:
        original = HTTPConnectionPool._put_conn
        if getattr(original, "_nika_closed_pool_return", False):
            return

        @wraps(original)
        def put_connection(pool: Any, connection: Any) -> None:
            try:
                original(pool, connection)
            except AttributeError as error:
                trace = error.__traceback__
                while trace is not None and trace.tb_next is not None:
                    trace = trace.tb_next
                if (
                    error.name != "qsize"
                    or error.obj is not None
                    or pool.pool is not None
                    or (
                        connection is not None
                        and not getattr(connection, "is_closed", False)
                    )
                    or trace is None
                    or trace.tb_frame.f_code is not original.__code__
                ):
                    raise
                # The full-pool path already closed this connection. Only its
                # size logging failed after concurrent pool eviction.

        put_connection._nika_closed_pool_return = True  # type: ignore[attr-defined]
        HTTPConnectionPool._put_conn = put_connection


def docker_client() -> Any:
    """Return one process-wide Docker SDK client.

    ``docker.from_env()`` opens a new connection pool each call; per-exec or
    per-API construction leaks sockets on long benchmark runs. The client is
    safe to share across threads.
    """
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                import docker

                patch_closed_pool_return()
                _client = docker.from_env()
    return _client


def isolated_container_pid(container: Any) -> int:
    """Require a running container whose network namespace is not the host's."""
    from nika.runtime.base import RuntimeCapabilityError

    current = container
    seen = set()
    pid = None
    while current.id not in seen:
        seen.add(current.id)
        current.reload()
        current_pid = int((current.attrs.get("State") or {}).get("Pid") or 0)
        if current_pid <= 1:
            raise RuntimeCapabilityError(f"Container {current.id} is not running")
        if pid is None:
            pid = current_pid
        mode = (current.attrs.get("HostConfig") or {}).get("NetworkMode")
        if not isinstance(mode, str) or mode == "host":
            raise RuntimeCapabilityError(
                f"Refusing lab operation in host or unknown network namespace: {current.id}"
            )
        if not mode.startswith("container:"):
            return pid
        current = current.client.containers.get(mode.partition(":")[2])
    raise RuntimeCapabilityError("Cannot resolve container network namespace")


def pause_container(container: Any) -> None:
    container.reload()
    if container.status != "paused":
        container.pause()


def lift_cpu_cap(container: Any) -> None:
    """Raise a container's NanoCPUs cap to every host CPU.

    Docker ignores ``NanoCPUs=0`` on update, so the cap cannot be cleared,
    only raised. docker-py 7.x ``Container.update()`` omits NanoCPUs.
    """
    if not int((container.attrs.get("HostConfig") or {}).get("NanoCpus") or 0):
        return
    api = container.client.api
    url = api._url("/containers/{0}/update", container.id)
    resp = api._post_json(url, data={"NanoCPUs": api.info()["NCPU"] * 10**9})
    api._raise_for_status(resp)


def lab_helpers(lab_name: str | None = None, *, all_labs: bool = False) -> list[Any]:
    """Find controller helpers by the label assigned at creation."""
    if not lab_name and not all_labs:
        return []
    label = "nika.lab_name" if all_labs else f"nika.lab_name={lab_name}"
    return docker_client().containers.list(all=True, filters={"label": label})


def remove_lab_helpers(lab_name: str | None = None, *, all_labs: bool = False) -> None:
    """Remove labeled controller helpers for one lab, or explicitly for all labs."""
    for container in lab_helpers(lab_name, all_labs=all_labs):
        container.remove(force=True)


def run_labelled_helper(
    client: Any,
    image: str,
    command: Any,
    *,
    lab_name: str,
    timeout_sec: float = _HELPER_WAIT_SEC,
    stop_timeout_sec: int = _HELPER_STOP_SEC,
    **kwargs: Any,
) -> bytes:
    """Run a short helper labelled for ``lab_name`` and always remove it.

    The helper is created detached so a blocked netlink call can be stopped.
    ``remove_lab_helpers`` can still find it if this process dies first.
    """
    labels = dict(kwargs.pop("labels", None) or {})
    labels["nika.lab_name"] = lab_name
    kwargs.pop("remove", None)
    kwargs.pop("detach", None)
    container = client.containers.run(
        image,
        command=command,
        detach=True,
        labels=labels,
        **kwargs,
    )
    try:
        try:
            result = container.wait(timeout=int(timeout_sec))
        except Exception as exc:
            try:
                container.stop(timeout=stop_timeout_sec)
            except Exception:
                pass
            raise RuntimeError(
                f"lab helper did not finish within {timeout_sec:.0f}s"
            ) from exc
        output = container.logs() or b""
        if isinstance(output, str):
            output = output.encode()
        code = int((result or {}).get("StatusCode", 1))
        if code:
            detail = output.decode("utf-8", "replace").strip() or f"exit {code}"
            raise RuntimeError(f"lab helper exited {code}: {detail}")
        return output
    finally:
        try:
            container.remove(force=True)
        except Exception:
            pass


def unpause_container(container: Any) -> None:
    container.reload()
    if container.status == "paused":
        container.unpause()
    elif container.status in {"created", "exited"}:
        container.start()
