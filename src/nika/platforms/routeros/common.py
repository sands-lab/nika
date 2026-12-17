"""MikroTik RouterOS platform constants, interface mappers, and config restore."""

from __future__ import annotations

import re

from nika.platforms.routeros.parse import routeros_terse_rows

# MikroTik licensing blocks redistributing / auto-building this image like nika/*.
IMAGE = "vrnetlab/mikrotik_routeros:7.21.5"
# Memory one RouterOS router (CHR VM in its vrnetlab container) needs;
# admission and Firecracker VM sizing use it.
ROUTER_MEMORY_MIB = 1024
# CPU one RouterOS router needs, millicores; Kathara gives each router 1.0 CPU.
ROUTER_CPU_MILLIS = 1000
# A CHR with the free license sends at most 1 Mbit/s per interface.
INTERFACE_RATE_KBPS = 1000

# RouterOS's mgmt IP lives on vrnetlab's internal bridge, reachable only from
# inside the container's network namespace.
MGMT_USER = "vrnetlab"
MGMT_PASSWORD = "VR-netlab9"
MGMT_ADDR = "172.31.255.30"

# A busy single-vCPU VM can be slow to accept SSH, so allow time to connect
# and retry transport failures (ssh exit 255); RouterOS's own replies pass through.
CLI_COMMAND = (
    "for _try in 1 2 3; do "
    f"sshpass -p {MGMT_PASSWORD} ssh -q -oStrictHostKeyChecking=no "
    f"-oConnectTimeout=5 {MGMT_USER}@{MGMT_ADDR} '{{command}}'; "
    "_rc=$?; [ $_rc -ne 255 ] && break; sleep 1; done; exit $_rc"
)


def routeros_interface(name: str) -> str:
    """Translate a reserved-layout container interface to its RouterOS port."""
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


def routeros_port(net_env: object, node: str, name: str) -> str:
    """Return the RouterOS port behind container interface ``name`` of ``node``."""
    if node in (getattr(net_env, "native_routers", None) or {}):
        return bridged_interface(name)
    return routeros_interface(name)


def routeros_container_interface(net_env: object, node: str, port: str) -> str | None:
    """Invert :func:`routeros_port`; ports without a container link give ``None``."""
    match = re.fullmatch(r"ether([0-9]+)", port)
    if match is None:
        return None
    converted = node in (getattr(net_env, "native_routers", None) or {})
    index = int(match[1]) - (2 if converted else 1)
    return f"eth{index}" if index >= (0 if converted else 1) else None


def bridge_member_command(name: str) -> str:
    """Attach a converted router's ``ethN`` to the bridge of its RouterOS port."""
    return f"ip link set {name} master bp{int(name[3:]) + 1}"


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
    """Return RouterOS commands that restore the menus changed since ``saved``."""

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
