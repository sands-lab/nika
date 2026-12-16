"""MikroTik RouterOS (vrnetlab) image, interface naming and Kathara machine helpers.

vrnetlab boots a RouterOS CHR QEMU VM inside each container. Its data NICs map
to container interfaces ``<prefix>1`` onwards (RouterOS ``ether2``…), and
RouterOS ``ether1`` is vrnetlab's internal management port. Two layouts use it:

* An ISP router built for RouterOS reserves
  container ``eth0``, so container ``ethN`` is RouterOS ``ether{N+1}``.
* A router converted from an FRR sketch keeps the environment's ``ethN``
  names, which tasks and failures address. Each ``ethN`` is bridged to a
  ``dp{N+1}`` veth that vrnetlab attaches, so ``ethN`` is ``ether{N+2}``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING

from nika.net_env.utils.kathara.docker_files.docker_images import image_exists
from nika.service.lab.routeros_api import CLI_COMMAND

if TYPE_CHECKING:
    from Kathara.model.Lab import Lab
    from Kathara.model.Machine import Machine

# MikroTik licensing blocks redistributing / auto-building this image like nika/*.
IMAGE = "vrnetlab/mikrotik_routeros:7.21.5"
# Memory one RouterOS router (CHR VM in its vrnetlab container) needs;
# admission and Firecracker VM sizing use it.
ROUTER_MEMORY_MIB = 1024
# CPU one RouterOS router needs, millicores; Kathara gives each router 1.0 CPU.
ROUTER_CPU_MILLIS = 1000

# vrnetlab FTPs this file into the VM after boot. RouterOS imports a file named
# ``*.auto.rsc`` on upload and writes the import result to ``*.auto.log``.
CONFIG_FILE_PATH = "/ftpboot/config.auto.rsc"
CONFIG_LOG_COMMAND = CLI_COMMAND.format(
    command=":put [/file get config.auto.log contents]"
)
_CONFIG_APPLIED = "Script file loaded and executed successfully"

# vrnetlab attaches 31 virtio NICs, including ether1 for management.
MAX_DATA_INTERFACES = 30

# QEMU does not propagate a container interface's link state to the guest NIC.
# vrnetlab keeps its own monitor connection open, so NIKA adds a second monitor
# and a watcher that mirrors each data interface's state with ``set_link``.
# Link failures then reach RouterOS as carrier loss, as they do on FRR; an
# interface missing from the container counts as down.
LINK_MONITOR_PORT = 4100
LINK_WATCHER_PATH = "/usr/local/bin/link-carrier"
_LINK_WATCHER = rf"""#!/bin/bash
# Mirror container interface state into RouterOS VM NIC carriers.
# Arguments: <container interface>:<vrnetlab NIC index> ...
declare -A applied
while true; do
  for pair in "$@"; do
    iface=${{pair%%:*}}; nic=${{pair##*:}}
    # A detached interface has no operstate and takes the carrier with it.
    state=$(cat /sys/class/net/$iface/operstate 2>/dev/null)
    [ -n "$state" ] && [ "$state" != down ] && link=on || link=off
    [ "${{applied[$nic]}}" = "$link" ] && continue
    # vrnetlab names the QEMU netdev of data NIC N pNN.
    printf 'set_link p%02d %s\n' "$nic" "$link" \
      | socat -t0.1 - TCP:127.0.0.1:{LINK_MONITOR_PORT} >/dev/null 2>&1 \
      && applied[$nic]=$link
  done
  sleep 0.1
done
"""
# The VM itself uses 256 MiB; the remainder covers QEMU and vrnetlab.
CONTAINER_MEMORY = "1g"
# Prefix of the veths a converted router hands to vrnetlab.
_BRIDGED_PREFIX = "dp"


# A CHR with the free license sends at most 1 Mbit/s per interface.
INTERFACE_RATE_KBPS = 1000


def routeros_interface(name: str) -> str:
    """Translate a reserved-layout container interface to its RouterOS port.

    The loopback bridge takes the name netlab's RouterOS templates give it.
    """
    if name == "lo":
        return "loopback"
    if re.fullmatch(r"eth[0-9]+", name):
        return f"ether{int(name[3:]) + 1}"
    raise ValueError(f"Unsupported RouterOS interface {name!r}")


def bridged_interface(name: str) -> str:
    """Translate a converted router's container interface to its RouterOS port."""
    if re.fullmatch(r"eth[0-9]+", name):
        return f"ether{int(name[3:]) + 2}"
    raise ValueError(f"Unsupported RouterOS interface {name!r}")


def routeros_port(net_env, node: str, name: str) -> str:
    """Return the RouterOS port behind container interface ``name`` of ``node``."""
    if node in (getattr(net_env, "native_routers", None) or {}):
        return bridged_interface(name)
    return routeros_interface(name)


def routeros_container_interface(net_env, node: str, port: str) -> str | None:
    """Invert :func:`routeros_port`; ports without a container link give ``None``."""
    match = re.fullmatch(r"ether([0-9]+)", port)
    if match is None:
        return None
    converted = node in (getattr(net_env, "native_routers", None) or {})
    index = int(match[1]) - (2 if converted else 1)
    return f"eth{index}" if index >= (0 if converted else 1) else None


def require_routeros_image(image: str = IMAGE) -> None:
    """Raise if the locally built RouterOS vrnetlab image is missing."""
    if image_exists(image):
        return
    raise RuntimeError(
        f"MikroTik RouterOS image {image!r} not found locally. Build it with:\n"
        "  ./scripts/install.sh --with-vendor-images\n"
        "That downloads CHR, clones hellt/vrnetlab into "
        ".nika_cache/vendor/vrnetlab, and tags the image. See "
        "docs/operations/network-scenarios.md#install-the-routeros-image "
        "for the manual fallback under the same cache path."
    )


def add_routeros_router(
    lab: Lab,
    name: str,
    *,
    data_interfaces: int,
    config: str | None = None,
    cpus: float = 1.0,
    mem: str = CONTAINER_MEMORY,
) -> Machine:
    """Create a RouterOS machine and reserve its management interface.

    ``data_interfaces`` must equal the number of links attached afterwards:
    vrnetlab waits, without a timeout, for that many container interfaces.
    Connect data links after this call so they receive ``eth1`` onwards.
    Pass ``config`` here or write it later with ``set_routeros_config``.
    """
    if not 1 <= data_interfaces <= MAX_DATA_INTERFACES:
        raise ValueError(
            f"RouterOS router {name!r} needs {data_interfaces} data interfaces; "
            f"vrnetlab supports 1 to {MAX_DATA_INTERFACES}."
        )
    machine = lab.new_machine(name, image=IMAGE, cpus=cpus, mem=mem)
    _boot_meta(machine, data_interfaces)
    set_routeros_startup(
        lab, name, links=[(f"eth{i}", i) for i in range(1, data_interfaces + 1)]
    )
    if config is not None:
        set_routeros_config(machine, config)
    lab.connect_machine_to_link(name, f"{name}_reserved0", machine_iface_number=0)
    return machine


def configure_routeros_router(
    lab: Lab,
    machine: Machine,
    config: str,
    interfaces: Sequence[str],
    *,
    link_commands: Iterable[str] = (),
) -> None:
    """Make an existing machine boot RouterOS behind its unchanged ``ethN`` links.

    ``interfaces`` are the machine's container interfaces in use; each becomes
    RouterOS ``ether{N+2}``. ``link_commands`` (such as ``tc netem`` on
    ``ethN``) keep shaping the traffic that leaves through those links.
    """
    if not 1 <= len(interfaces) <= MAX_DATA_INTERFACES:
        raise ValueError(
            f"RouterOS router {machine.name!r} needs {len(interfaces)} data "
            f"interfaces; vrnetlab supports 1 to {MAX_DATA_INTERFACES}."
        )
    indices = [int(name[3:]) + 1 for name in interfaces]
    if sorted(indices) != list(range(1, len(indices) + 1)):
        # vrnetlab waits, without a timeout, for one bridged link per port and
        # takes the ports in that order, so a gap would hang the boot and shift
        # every ``ether`` name away from ``bridged_interface``.
        raise ValueError(
            f"RouterOS router {machine.name!r} must use container interfaces "
            f"eth0 to eth{len(indices) - 1}, not {sorted(interfaces)}."
        )
    machine.update_meta({"image": IMAGE, "mem": CONTAINER_MEMORY, "cpus": 1.0})
    _boot_meta(machine, len(indices))
    machine.add_meta("env", f"CLAB_INTF_PREFIX={_BRIDGED_PREFIX}")
    if machine.fs.exists("etc/frr"):
        machine.fs.removetree("etc/frr")
    set_routeros_config(machine, config)
    # vrnetlab counts every ``dp*`` link, including one standing in for the
    # management interface it expects, before it starts the VM.
    setup = [
        f"ip link add {_BRIDGED_PREFIX}0 type dummy",
        f"ip link set {_BRIDGED_PREFIX}0 up",
    ]
    for name, index in zip(interfaces, indices, strict=True):
        setup.extend(_bridged_link_setup(name, index))
    set_routeros_startup(
        lab,
        machine.name,
        links=list(zip(interfaces, indices, strict=True)),
        setup=setup,
        link_commands=link_commands,
    )


def bridge_member_command(name: str) -> str:
    """Attach a converted router's ``ethN`` to the bridge of its RouterOS port."""
    return f"ip link set {name} master bp{int(name[3:]) + 1}"


def _bridged_link_setup(name: str, index: int) -> list[str]:
    veth, peer, bridge = f"{_BRIDGED_PREFIX}{index}", f"vp{index}", f"bp{index}"
    return [
        f"ip link add {veth} type veth peer name {peer}",
        f"ip link add {bridge} type bridge",
        f"ip link set {name} master {bridge}",
        f"ip link set {peer} master {bridge}",
        f"ip link set {name} up",
        f"ip link set {peer} up",
        f"ip link set {veth} up",
        f"ip link set {bridge} up",
    ]


def append_routeros_interface(lab: Lab, machine: Machine, interface: str) -> None:
    """Bridge an interface attached after a router's initial conversion."""
    count = int(machine.meta["envs"]["CLAB_INTFS"])
    if interface != f"eth{count}" or count >= MAX_DATA_INTERFACES:
        raise ValueError(f"Cannot append RouterOS interface {machine.name}:{interface}")
    startup = lab.fs.readtext(f"{machine.name}.startup")
    setup = _bridged_link_setup(interface, count + 1)
    lab.create_file_from_string(
        startup.rstrip() + "\n" + "\n".join(setup) + "\n", f"{machine.name}.startup"
    )
    machine.add_meta("env", f"CLAB_INTFS={count + 1}")


def _boot_meta(machine: Machine, data_nics: int) -> None:
    machine.add_meta("privileged", True)
    machine.add_meta("env", f"CLAB_INTFS={data_nics}")
    # vrnetlab's default datapath expects interfaces to appear after boot
    # (Containerlab's model). Kathara attaches them before the container
    # starts; macvtap wraps the interfaces that already exist.
    machine.add_meta("args", "--connection-mode macvtap")
    machine.add_meta(
        "env",
        "QEMU_ADDITIONAL_ARGS="
        f"-monitor tcp:127.0.0.1:{LINK_MONITOR_PORT},server,nowait",
    )
    machine.create_file_from_string(_LINK_WATCHER, LINK_WATCHER_PATH)


def set_routeros_startup(
    lab: Lab,
    name: str,
    *,
    links: Sequence[tuple[str, int]],
    setup: Iterable[str] = (),
    link_commands: Iterable[str] = (),
) -> None:
    """Write the container startup: link setup, link-level commands, carrier watcher.

    ``links`` pairs each container interface with its vrnetlab NIC index.
    ``link_commands`` run in the container on its ``ethN`` devices, such as
    ``tc netem`` propagation delay; they shape the VM's traffic like a cable.
    """
    pairs = " ".join(f"{iface}:{index}" for iface, index in links)
    lab.create_file_from_list(
        [
            *setup,
            *link_commands,
            f"nohup bash {LINK_WATCHER_PATH} {pairs} >/dev/null 2>&1 &",
        ],
        f"{name}.startup",
    )


def set_routeros_config(machine: Machine, config: str) -> None:
    """Install the startup script vrnetlab uploads after the VM boots."""
    # Keep protocol events and the import receipt; omit configuration command logs.
    script = (
        '/system logging set [find where topics~"info"] topics=info,!system\n'
        + config.rstrip()
        + '\n/file remove [find where name="config.auto.rsc"]\n'
    )
    machine.create_file_from_string(script, CONFIG_FILE_PATH)


def routeros_config_check(runtime, routers: Iterable[str]) -> bool:
    """Read every router's import log; see ``routeros_config_applied``."""
    from nika.probes.exec import exec_or_empty

    return routeros_config_applied(
        (router, exec_or_empty(runtime, router, CONFIG_LOG_COMMAND, timeout=20))
        for router in routers
    )


def with_routeros_config_check(runtime, routers: Iterable[str], result: dict) -> dict:
    """Add the startup-import check to a lab verification result."""
    applied = routeros_config_check(runtime, routers)
    result["checks"] = {"routeros_config_applied": applied, **result["checks"]}
    result["verified"] = bool(result["verified"] and applied)
    return result


def routeros_config_applied(outputs: Iterable[tuple[str, str]]) -> bool:
    """Return whether every router imported its startup configuration.

    ``outputs`` pairs each router with the output of ``CONFIG_LOG_COMMAND``.
    A missing log means the VM is still booting. A log reporting anything
    other than success is permanent, so it raises instead of waiting.
    """
    applied = True
    for router, output in outputs:
        text = output.strip()
        if _CONFIG_APPLIED in text:
            continue
        applied = False
        if text and not _config_log_pending(text):
            raise RuntimeError(
                f"RouterOS rejected the startup configuration on {router}: {text}"
            )
    return applied


def _config_log_pending(text: str) -> bool:
    # Before the upload, /file get reports a missing item; before the VM
    # accepts SSH, the exec wrapper returns no output or a timeout marker.
    return "no such item" in text or text.startswith("[TIMEOUT]")


# Menus a failure or counterexample may change, grouped so that items which
# reference each other are restored together; parents precede children.
_RESTORED_MENUS = (
    ("/ip firewall address-list",),
    ("/ip firewall filter",),
    ("/ip firewall nat",),
    ("/routing filter rule",),
    ("/ip route",),
    (
        "/routing ospf instance",
        "/routing ospf area",
        "/routing ospf interface-template",
    ),
    ("/routing isis instance", "/routing isis interface-template"),
    ("/routing bgp instance", "/routing bgp connection", "/routing bgp vpn"),
)


def routeros_restore_script(saved: str, current: str) -> str:
    """Return RouterOS commands that restore the menus changed since ``saved``.

    Both arguments are ``/export terse`` outputs. For each menu group whose
    static items differ, the script removes those items and re-adds the saved
    ones. Static address changes use selectors for the changed address and
    interface; unchanged management addresses are left alone. An empty script
    means nothing changed.
    """

    def lines(export: str) -> list[str]:
        return [line.rstrip() for line in export.splitlines() if line.startswith("/")]

    before, after = lines(saved), lines(current)
    if not any(line.startswith("/system identity ") for line in before):
        raise ValueError("Unrecognized RouterOS export")
    commands = []
    for menus in _RESTORED_MENUS:
        old = [
            line for line in before if line.startswith(tuple(m + " " for m in menus))
        ]
        new = [line for line in after if line.startswith(tuple(m + " " for m in menus))]
        if old != new:
            commands.extend(
                f"{menu} remove [find where !dynamic]" for menu in reversed(menus)
            )
            commands.extend(old)
    from nika.net_env.utils.routeros.parse import routeros_terse_rows

    old_addresses = [line for line in before if line.startswith("/ip address add ")]
    new_addresses = [line for line in after if line.startswith("/ip address add ")]
    for line in new_addresses:
        if line not in old_addresses:
            row = routeros_terse_rows(line)[0]
            address, interface = row["address"], row["interface"]
            commands.append(
                "/ip address remove [find where !dynamic "
                f'and address="{address}" and interface="{interface}"]'
            )
    commands.extend(line for line in old_addresses if line not in new_addresses)
    if any("'" in command for command in commands):
        raise ValueError("RouterOS export contains a single quote")
    return "; ".join(commands)
