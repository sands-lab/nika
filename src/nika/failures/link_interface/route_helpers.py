"""Parsing and reconstruction of ``ip -j route`` entries for link detach recovery."""

from __future__ import annotations

import json

_SKIP_ROUTE_PROTOS = frozenset(
    {"kernel", "bgp", "ospf", "isis", "rip", "zebra", "dhcp", "ra"}
)
_SKIP_ROUTE_TYPES = frozenset({"multicast", "broadcast", "local", "nat"})
_MAIN_TABLES = frozenset({None, 254, "254", "main"})
_LOCAL_TABLES = frozenset({255, "255", "local"})
_ROUTE_RESTORE_OK = "NIKA_ROUTE_OK"


def parse_ip_route_json(raw: str) -> list[dict] | None:
    """Parse ``ip -j route`` output into route objects; ``None`` if invalid."""
    text = raw.strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if isinstance(data, dict):
        return [data]
    return None


def _onlink(route: dict) -> bool:
    flags = route.get("flags") or []
    if isinstance(flags, str):
        return "onlink" in flags.lower()
    return any(str(flag).lower() == "onlink" for flag in flags)


def _link_local_gateway(gateway: object) -> bool:
    return str(gateway or "").lower().startswith("fe80:")


def _nexthops_on_intf(route: dict, intf: str) -> list[dict]:
    hops = route.get("nexthops")
    if not isinstance(hops, list):
        return []
    usable: list[dict] = []
    for hop in hops:
        if not isinstance(hop, dict):
            continue
        hop_dev = hop.get("dev")
        if hop_dev and str(hop_dev) != intf:
            continue
        if not hop.get("gateway"):
            continue
        usable.append(hop)
    return usable


def static_route_replace_command(family: str, route: dict, intf: str) -> str | None:
    """Return ``ip route replace`` for a non-daemon, non-RA route on ``intf``.

    Emits ``via`` / ``nexthop``, ``onlink``, ``src``, and ``table`` from the
    ``ip -j route`` object. Returns ``None`` when the route cannot be expressed.
    """
    proto = str(route.get("protocol") or "")
    if proto in _SKIP_ROUTE_PROTOS:
        return None
    dst = str(route.get("dst") or "")
    if not dst or dst.lower().startswith(("fe80:", "ff00:", "ff02:")):
        return None
    rtype = str(route.get("type") or "")
    if rtype in _SKIP_ROUTE_TYPES:
        return None
    table = route.get("table")
    if table in _LOCAL_TABLES:
        return None
    hops = _nexthops_on_intf(route, intf)
    raw_hops = route.get("nexthops")
    if isinstance(raw_hops, list) and raw_hops and not hops:
        return None
    gateway = route.get("gateway")
    parts = ["ip", family, "route", "replace"]
    if rtype and rtype != "unicast":
        parts.append(rtype)
    parts.append(dst)
    metric = route.get("metric")
    prefsrc = route.get("prefsrc") or route.get("src")

    def append_common() -> None:
        if metric is not None:
            parts.extend(["metric", str(metric)])
        if proto:
            parts.extend(["proto", proto])
        if prefsrc:
            parts.extend(["src", str(prefsrc)])
        if table not in _MAIN_TABLES:
            parts.extend(["table", str(table)])

    if hops:
        append_common()
        for hop in hops:
            parts.extend(["nexthop", "via", str(hop["gateway"])])
            parts.extend(["dev", str(hop.get("dev") or intf)])
            weight = hop.get("weight")
            if weight is not None:
                parts.extend(["weight", str(weight)])
            if _onlink(hop) or _link_local_gateway(hop.get("gateway")):
                parts.append("onlink")
        return " ".join(parts)
    if gateway:
        parts.extend(["via", str(gateway)])
    append_common()
    parts.extend(["dev", intf])
    if _onlink(route) or _link_local_gateway(gateway):
        parts.append("onlink")
    return " ".join(parts)


def save_l3_state(runtime, host: str, intf: str) -> tuple[list[str], list[str]]:
    """Capture non-link-local addresses and static routes bound to ``host:intf``."""
    addr_out = runtime.exec(host, f"ip -o addr show dev {intf} 2>/dev/null || true")
    saved_addrs: list[str] = []
    for line in addr_out.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[2] not in ("inet", "inet6"):
            continue
        if fields[3].lower().startswith("fe80:"):
            continue
        saved_addrs.append(fields[3])
    # Both families: a dual-stack host also loses its IPv6 default route.
    saved_routes: list[str] = []
    for family in ("-4", "-6"):
        route_out = runtime.exec(host, f"ip -j {family} route show dev {intf}")
        rows = parse_ip_route_json(route_out)
        if rows is None:
            raise RuntimeError(f"could not parse routes on {host}:{intf}: {route_out}")
        for row in rows:
            cmd = static_route_replace_command(family, row, intf)
            if cmd:
                saved_routes.append(cmd)
    return saved_addrs, saved_routes


def restore_l3_state(
    runtime,
    host: str,
    intf: str,
    saved_addrs: list[str],
    saved_routes: list[str],
) -> None:
    """Restore previously captured addresses and static routes on ``host:intf``."""
    for cidr in saved_addrs:
        runtime.exec(host, f"ip addr replace {cidr} dev {intf} 2>/dev/null || true")
    for cmd in saved_routes:
        out = runtime.exec(host, f"{cmd} && echo {_ROUTE_RESTORE_OK}")
        if _ROUTE_RESTORE_OK not in out:
            raise RuntimeError(f"restoring route failed: {cmd}: {out}")
