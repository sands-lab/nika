"""Shared XRd Control Plane image and Kathara machine helpers."""

from __future__ import annotations

import shlex
from collections.abc import Sequence

from nika.net_env.utils.kathara.docker_files.docker_images import image_exists
from nika.platforms.iosxr.common import (
    CONFIG_FILE_PATH as CONFIG_FILE_PATH,
)
from nika.platforms.iosxr.common import (
    IMAGE as IMAGE,
)
from nika.platforms.iosxr.common import (
    XR_ENTRYPOINT as XR_ENTRYPOINT,
)
from nika.platforms.iosxr.common import (
    XR_ZTP_DISABLE_ENV as XR_ZTP_DISABLE_ENV,
)
from nika.platforms.iosxr.common import (
    XRD_MEMORY as XRD_MEMORY,
)
from nika.platforms.iosxr.common import (
    build_xr_config_command as build_xr_config_command,
)
from nika.platforms.iosxr.common import (
    container_interface as container_interface,
)
from nika.platforms.iosxr.common import (
    iosxr_interface as iosxr_interface,
)

# Startup scripts run inside the container shell; double-quoted xr_cli args are fine.
_CLI_COMMAND = '/pkg/bin/xr_cli "{command}"'
_ZTP_APPLY_COMMAND = "/bin/bash -c 'source /pkg/bin/ztp_helper.sh; xrapply {file}'"


def configure_xrd_router(
    lab,
    machine,
    config: str,
    linux_interfaces: Sequence[str],
) -> None:
    """Make a Kathara machine boot XRd and apply ``config`` once XR is up.

    The machine keeps its name and links; ``linux_interfaces`` are the data
    ports XR takes over, named as :func:`iosxr_interface` maps them.
    """
    data_interfaces = [name for name in linux_interfaces if name != "lo"]
    if not data_interfaces:
        raise ValueError("XRd requires an Ethernet data interface")
    machine.update_meta({"image": IMAGE, "mem": XRD_MEMORY, "cpus": 1.0})
    machine.add_meta("privileged", True)
    machine.add_meta("ipv6", True)
    machine.add_meta("entrypoint", XR_ENTRYPOINT)
    machine.add_meta(
        "env",
        build_xr_interfaces_env(
            *((name, iosxr_interface(name)) for name in data_interfaces)
        ),
    )
    machine.add_meta("env", XR_ZTP_DISABLE_ENV)
    machine.create_file_from_string(config, CONFIG_FILE_PATH)
    lab.create_file_from_list(
        build_xr_startup_script(
            CONFIG_FILE_PATH, wait_iface=iosxr_interface(data_interfaces[0])
        ),
        f"{machine.name}.startup",
    )


def build_xr_interfaces_env(*linux_to_xr: tuple[str, str]) -> str:
    """Build ``XR_INTERFACES`` for eth→XR name mapping.

    Each entry is ``(linux_iface, xr_iface)``, e.g. ``("eth0", "GigabitEthernet0/0/0/0")``.
    """
    parts = [f"linux:{linux},xr_name={xr_name}" for linux, xr_name in linux_to_xr]
    return "XR_INTERFACES=" + ";".join(parts)


def build_xr_startup_script(
    config_path: str = CONFIG_FILE_PATH,
    *,
    wait_iface: str,
) -> list[str]:
    """Kathara startup: wait for XR, then retry failed native configuration calls.

    XR is ready when its CLI lists ``wait_iface``. Its configuration stays
    uncommitted until ``xrapply`` runs, so readiness cannot wait for a commit.
    """
    ready_cmd = (
        _CLI_COMMAND.format(command="show ipv4 interface brief")
        + f" | grep -q '^{wait_iface} '"
    )
    wait_ready = "\n".join(
        [
            "for _xr_wait in $(seq 1 300); do",
            f"  {ready_cmd} && break",
            "  sleep 3",
            "done",
        ]
    )

    # Namespace initialization can fail with multiple native error strings.
    # Retry the failed operation based on its exit status, not one message.
    apply_cmd = _ZTP_APPLY_COMMAND.format(file=config_path)
    apply_with_retry = "\n".join(
        [
            "apply_ok=0",
            "for _xr_apply_try in $(seq 1 40); do",
            f"  if _xr_apply_out=$({apply_cmd} 2>&1); then",
            '    echo "$_xr_apply_out"',
            "    apply_ok=1",
            "    break",
            "  fi",
            '  echo "$_xr_apply_out"',
            "  sleep 3",
            "done",
            '[[ "$apply_ok" -eq 1 ]] || { echo "ERROR: xrapply did not succeed after retries"; exit 1; }',
        ]
    )

    return [
        "pgrep xrd-startup; while [[ $? -eq 0 ]]; do sleep 3; pgrep xrd-startup; done",
        wait_ready,
        "source /pkg/bin/ztp_helper.sh; ztp_disable; ztp_kill_all; killall -9 pyztp2",
        apply_with_retry,
        f"rm -f -- {shlex.quote(config_path)}",
    ]


def require_xrd_image(image: str = IMAGE) -> None:
    """Raise if the local XRd Control Plane image is missing."""
    if image_exists(image):
        return
    raise RuntimeError(
        f"XRd Control Plane image {image!r} not found locally. Cisco's "
        "license requires loading it by hand, e.g.:\n"
        "  ./scripts/install.sh --with-vendor-images --xrd-tarball <Cisco .tgz>\n"
        "or load the bundle's inner image yourself:\n"
        "  tar -xzf <Cisco .tgz> xrd-control-plane-container-x64.dockerv1.tgz\n"
        "  docker load -i xrd-control-plane-container-x64.dockerv1.tgz\n"
        f"  docker tag <loaded-tag> {image}"
    )
