from __future__ import annotations

import os
import shutil
import subprocess
from typing import Any
from uuid import uuid4


def _docker_mod() -> Any | None:
    try:
        import docker
    except ImportError:
        return None
    return docker


def docker_available() -> bool:
    docker = _docker_mod()
    if docker is None:
        return False
    try:
        docker.from_env().ping()
    except Exception:
        return False
    return True


def commands_available(*commands: str) -> bool:
    return all(shutil.which(command) for command in commands)


def docker_image_available(image: str) -> bool:
    if not docker_available():
        return False
    docker = _docker_mod()
    assert docker is not None
    try:
        client = docker.from_env()
        if "@" in image:
            # ``images.list`` does not match pinned ``repo:tag@digest`` refs.
            client.images.get(image)
            return True
        return bool(client.images.list(name=image))
    except Exception:
        return False


def privileged_lab_supported() -> bool:
    """k3s labs need Docker privileged containers.

    Host root is not required when the user can talk to the Docker engine
    (typically via the ``docker`` group); NIKA patches Kathara's root-only gate.
    """
    if os.geteuid() == 0:
        return True
    return docker_available()


def linux_vrf_available() -> bool:
    """Return True when the host kernel can create Linux VRF devices.

    Kathara/enterprise_branch VRFs use the host kernel. GitHub-hosted Azure
    kernels often omit ``vrf.ko``; CI sets ``NIKA_CI_VRF=0|1`` after a probe.
    """
    forced = os.environ.get("NIKA_CI_VRF", "").strip()
    if forced == "0":
        return False
    if forced == "1":
        return True

    name = f"nika_{uuid4().hex[:10]}"
    for prefix in ([], ["sudo", "-n"]):
        if prefix and not shutil.which("sudo"):
            break
        link = [*prefix, "ip", "link"]
        create = subprocess.run(
            [*link, "add", name, "type", "vrf", "table", "110"],
            capture_output=True,
            check=False,
        )
        if create.returncode == 0:
            subprocess.run([*link, "del", name], check=True)
            return True
    return False
