"""Concrete FRR IPv4 BGP subset projected to IOS XR for Batfish."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from typing import Never

from nika.net_env.utils.kathara.frr_origin import BGP_ORIGIN_IFACE


def split_frr_ibgp(config: str) -> tuple[str, str]:
    """Separate concrete protocol blocks, including interleaved tool fragments.

    A saved FRR configuration may close with ``end``; nothing may follow it.
    """
    igp, bgp = [], []
    target = igp
    ended = False
    for line in config.splitlines(keepends=True):
        statement = line.strip()
        if ended and statement and not statement.startswith(("!", "#")):
            raise ValueError(f"FRR configuration continues after end: {statement!r}")
        if statement == "end":
            ended = True
            continue
        if line and not line[0].isspace() and not line.startswith(("!", "#")):
            if line.startswith(("interface ", "router ")):
                target = (
                    bgp
                    if (
                        line.strip() == f"interface {BGP_ORIGIN_IFACE}"
                        or line.startswith("router bgp ")
                    )
                    else igp
                )
            elif line.startswith(("ip prefix-list ", "route-map ")):
                target = bgp
            elif line.startswith(("hostname ", "log file ", "frr ", "ip forwarding")):
                target = igp
        target.append(line)
    return "".join(igp), "".join(bgp)


_FLAGS = {
    "no bgp default ipv4-unicast",
    "no bgp network import-check",
    "no bgp ebgp-requires-policy",
    "bgp default show-hostname",
    "bgp default show-nexthop-hostname",
    "bgp bestpath as-path multipath-relax",
}
_Attributes = dict[str, str | int]


def _reject(line: str) -> Never:
    raise ValueError(f"Unsupported FRR BGP configuration: {line!r}")


def _assign[K, V](target: dict[K, V], key: K, value: V) -> None:
    if key in target:
        _reject(f"duplicate {key}")
    target[key] = value


def _neighbor(peer: _Attributes, attribute: str, af: bool, line: str) -> None:
    """Distinguish session attributes from address-family policy bindings."""
    if not af:
        if match := re.fullmatch(r"remote-as ([0-9]+)", attribute):
            asn = int(match[1])
            if not 1 <= asn <= 4294967295:
                _reject(line)
            _assign(peer, "asn", asn)
        elif attribute == "update-source lo":
            _assign(peer, "source", "Loopback0")
        elif match := re.fullmatch(r"update-source eth([0-9]+)", attribute):
            _assign(peer, "source", f"GigabitEthernet0/0/0/{match[1]}")
        elif not attribute.startswith("description "):
            _reject(line)
    elif attribute in {"activate", "route-reflector-client", "next-hop-self"}:
        _assign(peer, attribute, True)
    elif match := re.fullmatch(r"route-map (\S+) (in|out)", attribute):
        _assign(peer, match[2], match[1])
    elif attribute not in {
        "send-community standard",
        "send-community large",
        "send-community extended",
    }:
        _reject(line)


@dataclass
class _Bgp:
    """Concrete FRR declarations, in input order until IOS XR rendering."""

    router: _Attributes = field(default_factory=dict)
    peers: dict[str, _Attributes] = field(default_factory=dict)
    prefixes: dict[str, dict[int, tuple[IPv4Network, int]]] = field(
        default_factory=dict
    )
    policies: dict[str, dict[int, _Attributes]] = field(default_factory=dict)
    addresses: list[IPv4Interface] = field(default_factory=list)
    networks: list[IPv4Network] = field(default_factory=list)
    flags: set[str] = field(default_factory=set)
    af: bool = False

    def router_line(self, line: str) -> None:
        if match := re.fullmatch(r"bgp (router-id|cluster-id) ([0-9.]+)", line):
            _assign(self.router, match[1], str(IPv4Address(match[2])))
        elif line in _FLAGS:
            if line in self.flags:
                _reject(line)
            self.flags.add(line)
        elif (
            line in {"address-family ipv4", "address-family ipv4 unicast"}
            and not self.af
        ):
            self.af = True
        elif line == "exit-address-family" and self.af:
            self.af = False
        elif line.startswith("network ") and self.af:
            prefix = IPv4Network(line.removeprefix("network "))
            if prefix in self.networks:
                _reject(line)
            self.networks.append(prefix)
        elif match := re.fullmatch(r"no neighbor ([0-9.]+) send-community all", line):
            if not self.af or str(IPv4Address(match[1])) not in self.peers:
                _reject(line)
        elif match := re.fullmatch(r"neighbor ([0-9.]+) (.+)", line):
            peer = self.peers.setdefault(str(IPv4Address(match[1])), {})
            _neighbor(peer, match[2], self.af, line)
        else:
            _reject(line)

    def parse(self, fragment: str) -> None:
        section = "global"
        clause: _Attributes = {}
        for raw in fragment.splitlines():
            line = raw.strip()
            if not line or line.startswith(("!", "#")):
                continue
            if line == "exit":
                # FRR's saved configuration closes interface, route-map and
                # router blocks explicitly.
                if section not in {"origin", "policy", "router"} or self.af:
                    _reject(line)
                section, clause = "global", {}
            elif line == f"interface {BGP_ORIGIN_IFACE}":
                if self.addresses or section == "origin":
                    _reject(line)
                section = "origin"
            elif match := re.fullmatch(
                r"ip prefix-list (\S+) seq ([0-9]+) permit ([0-9./]+)(?: le ([0-9]+))?",
                line,
            ):
                name, seq, prefix, limit = match.groups()
                network = IPv4Network(prefix)
                maximum = int(limit) if limit is not None else network.prefixlen
                if not network.prefixlen <= maximum <= 32:
                    _reject(line)
                _assign(
                    self.prefixes.setdefault(name, {}), int(seq), (network, maximum)
                )
                section = "global"
            elif match := re.fullmatch(r"route-map (\S+) (permit|deny) ([0-9]+)", line):
                name, action, seq = match.groups()
                clause = {"action": action}
                _assign(self.policies.setdefault(name, {}), int(seq), clause)
                section = "policy"
            elif match := re.fullmatch(r"router bgp ([0-9]+)", line):
                asn = int(match[1])
                if not 1 <= asn <= 4294967295:
                    _reject(line)
                if self.router.setdefault("asn", asn) != asn:
                    _reject("multiple BGP instances are outside the projection")
                section = "router"
                self.af = False
            elif section == "router":
                self.router_line(line)
            elif section == "policy":
                if match := re.fullmatch(r"match ip address prefix-list (\S+)", line):
                    _assign(clause, "prefix_list", match[1])
                elif match := re.fullmatch(r"set local-preference ([0-9]+)", line):
                    value = int(match[1])
                    if value > 4294967295:
                        _reject(line)
                    _assign(clause, "local_preference", value)
                elif match := re.fullmatch(r"call (\S+)", line):
                    _assign(clause, "call", match[1])
                else:
                    _reject(line)
            elif section == "origin" and line.startswith("ip address "):
                address = IPv4Interface(line.removeprefix("ip address "))
                if address in self.addresses:
                    _reject(line)
                self.addresses.append(address)
            elif section != "origin" or not (
                line == "no shutdown" or line.startswith("description ")
            ):
                _reject(line)

    def policy_lines(self) -> list[str]:
        lines = []
        for name, entries in sorted(self.prefixes.items()):
            lines.extend(
                [
                    f"prefix-set {name}",
                    ",\n".join(
                        f" {network}"
                        + (f" le {maximum}" if maximum > network.prefixlen else "")
                        for _, (network, maximum) in sorted(entries.items())
                    ),
                    "end-set",
                    "!",
                ]
            )
        for name, entries in sorted(self.policies.items()):
            lines.append(f"route-policy {name}")
            for _, entry in sorted(entries.items()):
                selector = entry.get("prefix_list")
                if selector is not None:
                    if selector not in self.prefixes:
                        _reject(f"undefined prefix-list {selector}")
                    lines.append(f" if destination in {selector} then")
                if "local_preference" in entry:
                    lines.append(f"  set local-preference {entry['local_preference']}")
                if "call" in entry:
                    if entry["call"] not in self.policies:
                        _reject(f"undefined route-map {entry['call']}")
                    lines.append(f"  apply {entry['call']}")
                lines.append("  done" if entry["action"] == "permit" else "  drop")
                if selector is not None:
                    lines.append(" endif")
            lines.extend([" drop", "end-policy", "!"])
        return lines


def project_frr_ibgp(
    fragment: str, *, allow_ebgp: bool = False, stub_addresses=()
) -> str:
    """Preserve concrete origins, sessions and supported route-map policies.

    This accepts the ordinary IPv4 iBGP sketch and the restricted direct-eBGP
    subset used with IS-IS, including counterexamples that change concrete
    attributes. It rejects features outside that subset rather than rebuilding
    policies from the design. *stub_addresses* (``address/len``) are connected
    stub links configured outside FRR; ``network`` statements may originate
    their prefixes.
    """
    if not fragment.strip():
        return ""
    bgp = _Bgp()
    bgp.parse(fragment)
    router, peers = bgp.router, bgp.peers
    flags, networks = bgp.flags, bgp.networks
    # FRR also accepts an address family ending at configuration-file EOF.
    if (
        not {"asn", "router-id"} <= router.keys()
        or "no bgp default ipv4-unicast" not in flags
    ):
        _reject("incomplete BGP instance")
    stubs = [IPv4Interface(address) for address in stub_addresses]
    connected = {a.network for a in [*bgp.addresses, *stubs]}
    if any(prefix not in connected for prefix in networks):
        _reject("non-connected origin in the connected-prefix subset")
    if any("asn" not in peer for peer in peers.values()):
        _reject("incomplete BGP peer")
    external_peers = any(peer["asn"] != router["asn"] for peer in peers.values())
    if external_peers and not allow_ebgp:
        _reject("external peers require the eBGP projection; same-AS iBGP peers only")

    lines = []
    for interface, addresses in (("Loopback1", bgp.addresses), ("Loopback2", stubs)):
        if addresses:
            lines.append(f"interface {interface}")
            lines.extend(f" ipv4 address {address}" for address in addresses)
            lines.append("!")
    lines.extend(bgp.policy_lines())
    lines.extend(
        [f"router bgp {router['asn']}", f" bgp router-id {router['router-id']}"]
    )
    if allow_ebgp and "no bgp ebgp-requires-policy" in flags:
        lines.append(" bgp unsafe-ebgp-policy")
    if allow_ebgp and "bgp bestpath as-path multipath-relax" in flags:
        lines.append(" bgp bestpath as-path multipath-relax")
    if "cluster-id" in router:
        lines.append(f" bgp cluster-id {router['cluster-id']}")
    lines.append(" address-family ipv4 unicast")
    lines.extend(f"  network {prefix}" for prefix in networks)
    lines.append(" !")
    for address, peer in sorted(peers.items()):
        lines.extend([f" neighbor {address}", f"  remote-as {peer['asn']}"])
        if "source" in peer:
            lines.append(f"  update-source {peer['source']}")
        if peer.get("activate"):
            lines.append("  address-family ipv4 unicast")
            if peer.get("route-reflector-client"):
                lines.append("   route-reflector-client")
            if peer.get("next-hop-self"):
                lines.append("   next-hop-self")
            for direction in ("in", "out"):
                if direction in peer:
                    if peer[direction] not in bgp.policies:
                        _reject(f"undefined route-map {peer[direction]}")
                    lines.append(f"   route-policy {peer[direction]} {direction}")
            lines.append("  !")
        lines.append(" !")
    lines.append("!")
    return "\n".join(lines) + "\n"
