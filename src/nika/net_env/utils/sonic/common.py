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

import subprocess
import time
from collections.abc import Iterable, Mapping

from nika.net_env.utils.kathara.docker_files.docker_images import image_exists
from nika.platforms.sonic.common import (
    BOOT_TIMEOUT_SEC as BOOT_TIMEOUT_SEC,
)
from nika.platforms.sonic.common import (
    CONFIG_DIR as CONFIG_DIR,
)
from nika.platforms.sonic.common import (
    HWSKU as HWSKU,
)
from nika.platforms.sonic.common import (
    HWSKU_DIR as HWSKU_DIR,
)
from nika.platforms.sonic.common import (
    IMAGE as IMAGE,
)
from nika.platforms.sonic.common import (
    KIND as KIND,
)
from nika.platforms.sonic.common import (
    PLATFORM as PLATFORM,
)
from nika.platforms.sonic.common import (
    PORT_MTU as PORT_MTU,
)
from nika.platforms.sonic.common import (
    SOURCE_IMAGE as SOURCE_IMAGE,
)
from nika.platforms.sonic.common import (
    container_iface as container_iface,
)
from nika.platforms.sonic.common import (
    sonic_port as sonic_port,
)
from nika.utils.locks import host_file_lock


def ensure_sonic_image(image: str = IMAGE) -> None:
    """Pull the SONiC-VS mirror by digest and apply the local tag if missing."""
    if image_exists(image):
        return
    from nika.config import cache_dir

    with host_file_lock(cache_dir() / "vendor" / "sonic" / "image.lock"):
        if image_exists(image):
            return
        subprocess.run(
            ["docker", "pull", "--platform", "linux/amd64", SOURCE_IMAGE],
            check=True,
        )
        subprocess.run(["docker", "tag", SOURCE_IMAGE, image], check=True)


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
    states = {}
    for line in (output or "").splitlines():
        fields = line.split()
        if len(fields) > 1:
            states[fields[0]] = fields[1]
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
    from nika.platforms.exec_helpers import rewrite_saved_config_files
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
