"""SONiC-VS image, interface naming and boot sequence on Containerlab.

NIKA runs the SONiC virtual switch from a pinned container image.
Containerlab's ``sonic-vs`` kind reserves container ``eth0`` for
management and starts supervisord after the lab's links exist. The virtual
switch SAI maps container data interface ``eth{k}`` to SONiC port
``Ethernet{4(k-1)}`` through the lane map NIKA writes for each node.

SONiC routes with FRR (``vtysh``) and forwards in the Linux kernel, so FRR
designs keep their semantics: CONFIG_DB holds ports and addresses, and FRR
holds the routing protocols.
"""

from __future__ import annotations

import fcntl
import re
import subprocess
import time
from collections.abc import Iterable, Mapping

from nika.net_env.utils.kathara.docker_files.docker_images import image_exists

# The mirror preserves the filesystem of SONiC 202505 build 1238524.
IMAGE = "docker-sonic-vs:202505-1238524"
SOURCE_IMAGE = (
    "ghcr.io/zhihao1998/docker-sonic-vs"
    "@sha256:1f8b1410814ec2040dbeb8f6c8e39dfe411b0f0afa9d7544fd428b24c5680138"
)

KIND = "sonic-vs"
PLATFORM = "x86_64-kvm_x86_64-r0"
HWSKU = "Force10-S6000"
HWSKU_DIR = f"/usr/share/sonic/device/{PLATFORM}/{HWSKU}"
# Read-only bind of the node's generated files.
CONFIG_DIR = "/etc/sonic/startup"
PORT_MTU = 9100
# Memory one SONiC router needs, with headroom: Firecracker lab images of the
# SNDlib ISPs on SONiC use 2.4-2.9 GiB for 10-11 routers and as many hosts.
ROUTER_MEMORY_MIB = 256
# CPU one SONiC router needs, millicores, with headroom. isp_pdh's 11 routers
# idle near 0.3 cores and hold 2.5-3.5 cores after a short start spike.
ROUTER_CPU_MILLIS = 250

BOOT_TIMEOUT_SEC = 900

_CONTAINER_IFACE = re.compile(r"eth([1-9][0-9]*)")
_PORT = re.compile(r"Ethernet(0|[1-9][0-9]*)")


def sonic_port(container_iface: str) -> str:
    """Map container data interface ``eth{k}`` to SONiC port ``Ethernet{4(k-1)}``."""
    match = _CONTAINER_IFACE.fullmatch(container_iface)
    if not match:
        raise ValueError(f"Not a SONiC-VS data interface: {container_iface!r}")
    return f"Ethernet{4 * (int(match[1]) - 1)}"


def container_iface(port: str) -> str:
    """Invert :func:`sonic_port`."""
    match = _PORT.fullmatch(port)
    if not match or int(match[1]) % 4:
        raise ValueError(f"Not a SONiC-VS port: {port!r}")
    return f"eth{int(match[1]) // 4 + 1}"


def ensure_sonic_image(image: str = IMAGE) -> None:
    """Pull the SONiC-VS mirror by digest and apply the local tag if missing."""
    if image_exists(image):
        return
    from nika.config import CACHE_DIR

    cache = CACHE_DIR / "vendor" / "sonic"
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / "image.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            if image_exists(image):
                return
            subprocess.run(
                ["docker", "pull", "--platform", "linux/amd64", SOURCE_IMAGE],
                check=True,
            )
            subprocess.run(["docker", "tag", SOURCE_IMAGE, image], check=True)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


# Services that must run once SONiC's start.sh has finished.
BOOT_SERVICES = ("orchagent", "syncd", "zebra", "fpmsyncd")
# Supervisord states that mean a boot service has stopped after start.sh.
_BOOT_FAILED = frozenset({"FATAL", "STOPPED", "EXITED"})


def _boot_state(runtime, node: str) -> str:
    """Return ``booting``, ``ready`` or ``failed``.

    The image's start.sh exits non-zero after starting every service because
    its last command names a program this build does not define, so readiness
    is the services running, not the script's exit status. STARTING, BACKOFF,
    and a missing status are still boot; FATAL, STOPPED, and EXITED are not.
    """
    output = runtime.exec(
        node, "supervisorctl status start.sh " + " ".join(BOOT_SERVICES), timeout=20
    )
    states = dict(
        line.split()[:2]
        for line in (output or "").splitlines()
        if len(line.split()) > 1
    )
    if states.get("start.sh") != "EXITED":
        return "booting"
    pending = False
    for service in BOOT_SERVICES:
        state = states.get(service)
        if state == "RUNNING":
            continue
        if state in _BOOT_FAILED:
            return "failed"
        pending = True
    return "booting" if pending else "ready"


def activate_sonic_routers(
    runtime,
    daemons: Mapping[str, Iterable[str]],
    *,
    timeout: float = BOOT_TIMEOUT_SEC,
) -> None:
    """Wait for SONiC to boot on each router, then start FRR with its design.

    ``daemons`` names, per router, the FRR daemons beyond zebra and staticd
    (which SONiC starts) that the router's ``frr.conf`` needs.
    """
    from nika.utils.parallel import bounded_parallel_map

    deadline = time.monotonic() + timeout

    def activate(item) -> str | None:
        node, needed = item
        while (state := _boot_state(runtime, node)) != "ready":
            if state == "failed" or time.monotonic() > deadline:
                log = runtime.exec(node, "tail -20 /var/log/syslog", timeout=20)
                return f"{node}: SONiC boot {state}\n{log}"
            time.sleep(3)
        output = runtime.exec(
            node,
            f"supervisorctl start {' '.join(sorted(set(needed)))} && "
            "vtysh -b > /tmp/frr-boot.log 2>&1; "
            "echo rc=$?; grep -iE 'error|unknown|warning' /tmp/frr-boot.log",
            timeout=120,
        )
        if "rc=0" not in output:
            return f"{node}: FRR configuration failed\n{output}"
        return None

    errors = [
        error
        for error in bounded_parallel_map(activate, sorted(daemons.items()))
        if error
    ]
    if errors:
        raise RuntimeError("SONiC activation failed:\n" + "\n".join(errors))


def align_saved_configs(runtime, routers: Iterable[str], timestamp: float) -> None:
    """Save current CONFIG_DB on each router and align saved-file metadata."""
    from nika.runtime.shared.config_files import rewrite_saved_config_files
    from nika.utils.parallel import bounded_parallel_map

    def save(node):
        output = runtime.exec(
            node,
            "sonic-cfggen -d --print-data > /etc/sonic/config_db.json && echo config_db_saved",
            timeout=60,
        )
        if "config_db_saved" not in output.splitlines():
            raise RuntimeError(f"Cannot save SONiC CONFIG_DB on {node}: {output}")

    routers = list(routers)
    bounded_parallel_map(save, routers)
    rewrite_saved_config_files(
        runtime.exec, routers, "/etc/sonic", "config_db.json", timestamp
    )
