"""Resolve Docker containers for Kathara lab machines."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from docker.errors import NotFound
from docker.models.containers import Container
from Kathara import utils
from Kathara.exceptions import MachineNotFoundError
from Kathara.manager.docker.DockerManager import DockerManager
from Kathara.manager.Kathara import Kathara


def get_machine_container(*, lab_name: str, host_name: str) -> Container:
    """Return the Docker container for ``host_name`` inside ``lab_name``."""
    kathara = Kathara.get_instance()
    manager = kathara.manager
    if isinstance(manager, DockerManager):
        # Docker inspect by name avoids listing all machines for every command.
        # Check the same labels as Kathará's lookup, even on a name match.
        lab_hash = utils.generate_urlsafe_hash(lab_name)
        name = manager.docker_machine.get_container_name(host_name, lab_hash)
        if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name):
            try:
                container = manager.client.containers.get(name)
            except NotFound:
                pass
            else:
                expected = {
                    "app": "kathara",
                    "lab_hash": lab_hash,
                    "name": host_name,
                    "user": utils.get_current_user_name(),
                }
                if all(container.labels.get(k) == v for k, v in expected.items()):
                    return container

    # A machine can still be discoverable by labels after a rename.
    try:
        return kathara.get_machine_api_object(machine_name=host_name, lab_name=lab_name)
    except MachineNotFoundError as exc:
        raise ValueError(
            f"No container found for host {host_name!r} in lab {lab_name!r}."
        ) from exc


def list_lab_containers(*, lab_name: str) -> list[dict[str, Any]]:
    """Return running Kathara devices for ``lab_name`` (docker-ps-like metadata)."""
    containers = Kathara.get_instance().get_machines_api_objects(lab_name=lab_name)
    rows: list[dict[str, Any]] = []
    for container in containers:
        labels = container.labels or {}
        # ``container.image`` costs one Docker API call per container; the
        # create-time reference is already in the listed attrs.
        image = (container.attrs.get("Config") or {}).get("Image") or (
            container.attrs.get("Image", "")
        )
        rows.append(
            {
                "container_id": container.short_id,
                "name": labels.get("name", "—"),
                "container_name": container.name.lstrip("/"),
                "image": image,
                "status": container.status,
            }
        )
    return sorted(rows, key=lambda row: row["name"])


def link_members(link: Any) -> tuple[str, ...]:
    """Machine names attached to one Kathara collision domain, in Docker order."""
    return tuple(
        name
        for name in (
            (container.labels or {}).get("name") for container in link.containers
        )
        if name
    )


def link_neighbors(links: Iterable[Any], node: str) -> list[str]:
    """Machines sharing a collision domain with ``node``.

    A collision domain may hold one endpoint (a dangling link) or several
    (a shared LAN); every other member is a neighbor.
    """
    results: list[str] = []
    for link in links:
        if not link.name:
            continue
        members = link_members(link)
        if node in members:
            results.extend(name for name in members if name != node)
    return results
