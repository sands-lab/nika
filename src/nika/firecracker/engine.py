"""Prepare a release's engine and its Docker images in an otherwise empty VM."""

from __future__ import annotations

import json
import secrets
import shlex
from contextlib import closing
from pathlib import Path
from typing import Any

from nika.engine_protocol import API_VERSION, negotiate_api_version
from nika.firecracker.base import (
    PROXY_PORT,
    _load_image,
    _start_docker_proxy,
    _stop_docker_proxy,
    guest_remote_token,
)
from nika.firecracker.vmm import HostProxy, VsockForwarder, guest_exec, wait_http_ok


def engine_variant(
    image: str,
    release: str,
    split: str,
    images: list[str],
    scenario: str | None = None,
    *,
    api_version: int = API_VERSION,
) -> dict[str, Any]:
    """Tasks with the same engine and VM size share a network-free snapshot."""
    from nika.firecracker.image import vm_cpus, vm_memory_mib

    size = {"scenario": scenario}
    return {
        "engine": {
            "image": image,
            "release": release,
            "split": split,
            "images": images,
            # Preserve existing snapshot keys for the default protocol.
            **({"api_version": api_version} if api_version != API_VERSION else {}),
        },
        "memory_mib": vm_memory_mib(size, pinned_engine=True),
        "cpus": vm_cpus(size),
    }


def preflight_vm(
    image: str,
    release: str,
    split: str,
    images: list[str],
    results_root: Path,
    *,
    api_version: int = API_VERSION,
):
    """List tasks on a disposable copy, so the engine checks only guest Docker."""
    from nika.firecracker.base import ensure_base
    from nika.firecracker.trial import TrialLab

    ensure_base(system_only=True)
    variant = engine_variant(image, release, split, images, api_version=api_version)
    return TrialLab(
        variant,
        trial_key=f"preflight-{secrets.token_hex(8)}",
        owner=str(results_root),
    )


def prepare_engine(
    uds: Path,
    *,
    image: str,
    release: str,
    images: list[str],
    split: str,
    api_version: int = API_VERSION,
) -> None:
    """Run the pinned image's own image builder while the VM has a build proxy."""
    from nika.benchmark_engine.lab_host import lab_host_engine
    from nika.firecracker.image import DAEMON_PORT
    from nika.remote.client import RemoteClient
    from nika.remote.config import RemoteConfig

    api_version = negotiate_api_version([api_version])
    print(f"[firecracker] loading engine {image}", flush=True)
    _load_image(uds, image)
    with closing(HostProxy(uds.parent, PROXY_PORT)):
        _start_docker_proxy(uds)
        wait_http_ok(uds, DAEMON_PORT)
        # list_tasks checks and pins upstream images on engines that deploy
        # them by tag. Run that preflight in the guest's own Docker store.
        with closing(VsockForwarder(uds, DAEMON_PORT)) as daemon:
            remote = RemoteClient(
                RemoteConfig(
                    enabled=True,
                    url=f"http://127.0.0.1:{daemon.port}",
                    artifact_root="",
                    token=guest_remote_token(uds),
                )
            )
            with lab_host_engine(
                {"image": image, "api": {"version": api_version}},
                release=release,
                results_root=Path("/home/ubuntu/results"),
                remote=remote,
            ) as (client, actual):
                if actual != image:
                    raise RuntimeError(
                        f"Guest loaded engine {actual}, expected {image}"
                    )
                client.api_version = api_version
                client.list_tasks(release, split)
        print("[firecracker] preparing the engine's runtime images", flush=True)
        proxy = f"http://127.0.0.1:{PROXY_PORT}"
        config = json.dumps(
            {"proxies": {"default": {"httpProxy": proxy, "httpsProxy": proxy}}}
        )
        # The image builder ships with the engine. Use its runtime inventory
        # where available, otherwise the release manifest's required images.
        command = """
set -eu
mkdir -p /root/.docker
cat > /root/.docker/config.json
# Older engines use their SDK's default driver. Install it in the guest while
# Docker still has registry access, before the snapshot goes offline.
python - <<'PY'
import docker
from Kathara import utils
from Kathara.setting.Setting import Setting
from nika.runtime import kathara

plugins = docker.from_env().plugins
drivers = getattr(kathara, "NETWORK_PLUGINS", None) or [Setting.get_instance().network_plugin]
for driver in drivers:
    ref = f"{driver}:{utils.get_architecture()}"
    try:
        plugin = plugins.get(ref)
    except docker.errors.NotFound:
        plugin = plugins.install(ref)
    if not plugin.enabled:
        plugin.enable()
PY
if nika images list --help >/dev/null 2>&1; then
    nika images list > /tmp/runtime-images
    set -- "$@" $(cat /tmp/runtime-images)
fi
builder=$(find src/nika -path '*/docker_files/docker_images.py')
test -f "$builder" || { echo "Engine has no Docker image builder"; exit 1; }
exec python -u "$builder" -- "$@"
"""
        guest_exec(
            uds,
            shlex.join(
                [
                    "docker",
                    "run",
                    "--rm",
                    "-i",
                    "--network=host",
                    # Buildx fetches registry tokens in the client process.
                    "-e",
                    f"HTTPS_PROXY={proxy}",
                    "-v",
                    "/var/run/docker.sock:/var/run/docker.sock",
                    "--entrypoint",
                    "sh",
                    image,
                    "-c",
                    command,
                    "prepare",
                    *images,
                ]
            ),
            stdin=config.encode(),
            timeout=3600,
        )
        _stop_docker_proxy(uds)
    wait_http_ok(uds, DAEMON_PORT)
