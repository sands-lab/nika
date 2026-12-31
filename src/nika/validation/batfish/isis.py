"""Restricted FRR IS-IS projection into native IOS XR configuration."""

from __future__ import annotations

import re
from dataclasses import dataclass
from ipaddress import IPv4Interface
from typing import Never

from nika.net_env.routing.igp.frr import ISIS_PROCESS
from nika.validation.batfish.frr_ibgp import project_frr_ibgp, split_frr_ibgp

_IFACE_RE = re.compile(r"(?:lo|eth[0-9]+)\Z")
_METRIC_RE = re.compile(r"isis metric ([0-9]+)\Z")
_ADDRESS_RE = re.compile(r"ip address ([0-9.]+/[0-9]+)\Z")
_NET_RE = re.compile(
    r"(?:[0-9A-Fa-f]{2}|[0-9A-Fa-f]{4})(?:\.(?:[0-9A-Fa-f]{2}|[0-9A-Fa-f]{4}))+\Z"
)


def _reject(node: str, line: str) -> Never:
    raise ValueError(f"Unsupported FRR IS-IS config on {node}: {line!r}")


@dataclass
class _Circuit:
    address: IPv4Interface | None = None
    metric: int | None = None
    passive: bool = False
    enabled: bool = False
    level_two: bool = False
    point_to_point: bool = False

    def parse(self, node: str, line: str) -> None:
        if match := _ADDRESS_RE.fullmatch(line):
            if self.address is not None:
                _reject(node, line)
            try:
                self.address = IPv4Interface(match[1])
            except ValueError:
                _reject(node, line)
        elif match := _METRIC_RE.fullmatch(line):
            if self.metric is not None:
                _reject(node, line)
            metric = int(match[1])
            if metric > 16_777_214:
                _reject(node, line)
            self.metric = metric
        elif line == f"ip router isis {ISIS_PROCESS}" and not self.enabled:
            self.enabled = True
        elif (
            line in {"isis circuit-type level-2-only", "isis circuit-type level-2"}
            and not self.level_two
        ):
            self.level_two = True
        elif line == "isis passive" and not self.passive:
            self.passive = True
        elif line == "isis network point-to-point" and not self.point_to_point:
            self.point_to_point = True
        elif line != "no shutdown" and not line.startswith("description "):
            _reject(node, line)

    def validated(self, node: str, name: str) -> dict:
        if not self.enabled:
            if (
                self.passive
                or self.level_two
                or self.metric is not None
                or self.point_to_point
            ):
                raise ValueError(
                    f"Incomplete disabled FRR IS-IS interface on {node}:{name}"
                )
        elif self.metric == 0 and not self.passive:
            raise ValueError(f"IS-IS metric 0 requires a passive circuit on {node}")
        elif name == "lo":
            if (
                not self.passive
                or self.level_two
                or self.metric not in (None, 0)
                or self.point_to_point
            ):
                raise ValueError(f"Unsupported FRR IS-IS loopback config on {node}")
        elif not self.level_two:
            raise ValueError(f"Incomplete FRR IS-IS interface config on {node}:{name}")
        return {
            "address": self.address,
            "metric": self.metric if self.metric is not None else 10,
            "passive": self.passive,
            "point_to_point": self.point_to_point,
            "enabled": self.enabled,
        }


def _router_setting(node: str, line: str, values: dict[str, str]) -> None:
    # These settings do not alter steady-state routing.
    if line in {
        "log-adjacency-changes",
        "hostname dynamic",
        "lsp-timers gen-interval 1 refresh-interval 900 max-lifetime 1800",
    }:
        return
    key, _, value = line.partition(" ")
    if key in values:
        _reject(node, line)
    if line.startswith("net "):
        if not _NET_RE.fullmatch(value):
            _reject(node, line)
        octets = bytes.fromhex(value.replace(".", ""))
        if not 8 <= len(octets) <= 20 or octets[-1] != 0:
            _reject(node, line)
    elif line not in {"is-type level-2-only", "is-type level-2", "metric-style wide"}:
        _reject(node, line)
    values[key] = value


def parse_frr_isis(node: str, config: str) -> tuple[str, dict[str, dict]]:
    """Parse the generated L2-only, wide-metric FRR IPv4 IS-IS subset.

    Interface addresses may be absent in a syntactically valid candidate so
    callers can validate withdrawal mutations against the original sketch.
    Both the rendered file and the file ``write memory`` saves are accepted.
    The saved file omits defaults, so an absent interface metric is FRR's
    default IS-IS metric (10) and an absent metric style is wide.
    """
    router: dict[str, str] = {}
    circuits: dict[str, _Circuit] = {}
    current: _Circuit | None = None
    in_router = False
    seen: set[str] = set()
    for raw in config.splitlines():
        line = raw.strip()
        if not line or line.startswith(("!", "#")):
            continue
        if line == "exit":
            # FRR's saved configuration closes every interface and router
            # block explicitly.
            if current is None and not in_router:
                _reject(node, line)
            current, in_router = None, False
            continue
        if line.startswith("interface "):
            name = line.removeprefix("interface ")
            if not _IFACE_RE.fullmatch(name):
                _reject(node, line)
            current, in_router = circuits.setdefault(name, _Circuit()), False
            continue
        # A log directive is legal even inside an existing section.
        if line in {
            "log file /var/log/frr/frr.log",
            "log file /var/log/frr/frr.log informational",
        }:
            if line in seen:
                _reject(node, line)
            seen.add(line)
            continue
        if line == f"router isis {ISIS_PROCESS}":
            current, in_router = None, True
        elif current is not None:
            current.parse(node, line)
            continue
        elif in_router:
            _router_setting(node, line, router)
            continue
        elif line not in {
            "frr version 10.5.3",
            "frr defaults traditional",
            "ip forwarding",
            # vtysh's choice of one integrated file; no routing effect.
            "service integrated-vtysh-config",
            f"hostname {node}",
        }:
            _reject(node, line)
        if line in seen:
            _reject(node, line)
        seen.add(line)

    # Only ``metric-style wide`` is accepted above, and FRR omits it as the default.
    if not {"net", "is-type"} <= router.keys():
        raise ValueError(f"Incomplete FRR IS-IS configuration on {node}")
    if not {"frr defaults traditional", f"hostname {node}"} <= seen:
        raise ValueError(f"Incomplete FRR configuration header on {node}")
    if not circuits:
        raise ValueError(f"FRR IS-IS config on {node} has no interfaces")
    interfaces = {
        name: circuit.validated(node, name) for name, circuit in circuits.items()
    }
    if "lo" not in interfaces:
        raise ValueError(f"FRR IS-IS config on {node} has no loopback")
    return router["net"], interfaces


def project_frr_isis(
    node: str, config: str, *, shutdown=(), allow_ebgp=False, stub_addresses=()
) -> str:
    """Translate one supported FRR config to native IOS XR IS-IS syntax."""
    igp_config, bgp_fragment = split_frr_ibgp(config)
    net, interfaces = parse_frr_isis(node, igp_config)
    lines = [f"hostname {node}"]
    for original, details in interfaces.items():
        native = _native_interface(original)
        lines.append(f"interface {native}")
        if details["address"] is not None:
            lines.append(f" ipv4 address {details['address']}")
        if (node, original) in shutdown:
            lines.append(" shutdown")
        lines.append("!")
    lines.extend(
        [
            f"router isis {ISIS_PROCESS}",
            f" net {net}",
            " is-type level-2-only",
            " address-family ipv4 unicast",
            "  metric-style wide",
            " !",
        ]
    )
    for original, details in interfaces.items():
        if not details["enabled"]:
            continue
        lines.extend([f" interface {_native_interface(original)}"])
        if original != "lo":
            lines.append("  circuit-type level-2-only")
        if details["point_to_point"]:
            lines.append("  point-to-point")
        if details["passive"]:
            lines.append("  passive")
        lines.extend(
            [
                "  address-family ipv4 unicast",
                f"   metric {details['metric']} level 2",
                "  !",
                " !",
            ]
        )
    lines.append("!")
    return (
        "\n".join(lines)
        + "\n"
        + project_frr_ibgp(
            bgp_fragment, allow_ebgp=allow_ebgp, stub_addresses=stub_addresses
        )
    )


def _native_interface(original: str) -> str:
    if original == "lo":
        return "Loopback0"
    match = re.fullmatch(r"eth([0-9]+)", original)
    if match is None:
        raise ValueError(f"Unsupported FRR interface name {original!r}")
    return f"GigabitEthernet0/0/0/{match.group(1)}"
