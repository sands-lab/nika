from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext, suppress
from typing import Any

from nika.config import runtime_dir
from nika.utils.locks import host_file_lock

PYBATFISH_VERSION = "2025.7.7.2423"
BATFISH_IMAGE = "nika/batfish:2025.07.07.2423-frr-next-hop-self"
BATFISH_CONTAINER_NAME = "nika-batfish-2025-07-07-2423-frr-next-hop-self"


def ensure_batfish_service(
    *, host: str = "127.0.0.1", port: int = 9996, timeout_sec: float = 120
) -> dict[str, Any]:
    """Start or reuse the pinned Batfish build with the FRR next-hop correction."""
    with batfish_service(
        host=host, port=port, timeout_sec=timeout_sec, persistent=True
    ) as (versions, _):
        return versions


@contextmanager
def batfish_service(
    *,
    host: str = "127.0.0.1",
    port: int = 9996,
    timeout_sec: float = 120,
    persistent: bool = False,
) -> Iterator[tuple[dict[str, Any], int]]:
    """Reuse a running analyzer or own a private one for this validation."""
    if host not in {"127.0.0.1", "localhost"}:
        yield _wait_for_service(host, port, timeout_sec), port
        return
    try:
        import docker
        from docker.errors import APIError, NotFound
    except ImportError as exc:
        raise RuntimeError(
            "Batfish validation requires `uv sync --extra batfish`."
        ) from exc

    with closing(docker.from_env()) as client:
        lock = (
            host_file_lock(runtime_dir() / "batfish-service.lock")
            if persistent
            else nullcontext()
        )
        with lock:
            try:
                container = client.containers.get(BATFISH_CONTAINER_NAME)
            except NotFound:
                container = None
            if (
                container is not None
                and container.status != "running"
                and not persistent
            ):
                container = None
            remove_on_exit = container is None and not persistent
            if container is None:
                try:
                    client.images.get(BATFISH_IMAGE)
                except NotFound:
                    from nika.config import REPO_ROOT

                    client.images.build(
                        path=str(REPO_ROOT / "scripts" / "batfish"),
                        tag=BATFISH_IMAGE,
                        rm=True,
                    )
                try:
                    container = client.containers.create(
                        BATFISH_IMAGE,
                        name=BATFISH_CONTAINER_NAME if persistent else None,
                        ports={"9996/tcp": ("127.0.0.1", port if persistent else 0)},
                        environment={"JAVA_TOOL_OPTIONS": f"-Xmx{_batfish_heap()}"},
                    )
                except APIError as exc:
                    if not persistent or exc.status_code != 409:
                        raise
                    container = client.containers.get(BATFISH_CONTAINER_NAME)
            if remove_on_exit or container.status != "running":
                container.start()
        try:
            if remove_on_exit and not persistent:
                container.reload()
                port = int(
                    container.attrs["NetworkSettings"]["Ports"]["9996/tcp"][0][
                        "HostPort"
                    ]
                )
            versions = _wait_for_service(host, port, timeout_sec)
            versions["container_id"] = container.id
            versions["container_image"] = BATFISH_IMAGE
            yield versions, port
        finally:
            if remove_on_exit:
                with suppress(NotFound):
                    container.remove(force=True)


def _batfish_heap() -> str:
    from nika.run_config.loader import get_run_config

    return get_run_config().nika.static_validation.batfish_heap


def _wait_for_service(host: str, port: int, timeout_sec: float) -> dict[str, Any]:
    try:
        from pybatfish.client.session import Session
    except ImportError as exc:
        raise RuntimeError(
            "Batfish validation requires `uv sync --extra batfish`."
        ) from exc
    deadline = time.monotonic() + timeout_sec
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            session = Session(host=host, port_v2=port, load_questions=False)
            return dict(session.get_component_versions())
        except Exception as exc:  # noqa: BLE001 - service is still starting
            last_error = exc
            time.sleep(1)
    raise RuntimeError(f"Batfish did not become ready at {host}:{port}: {last_error}")
