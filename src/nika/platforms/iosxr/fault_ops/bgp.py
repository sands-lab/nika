"""IOS XR (XRd) BGP fault operations."""

from __future__ import annotations

import ipaddress
import itertools
import re

from nika.platforms.iosxr.common import (
    bgp_networks,
    iosxr_bgp_prefix_paths,
    iosxr_bgp_table_prefixes,
    parse_iosxr_bgp_summary,
    rewrite_router_bgp_asn,
)
from nika.platforms.iosxr.fault_ops.base import (
    _FILTER_ACL,
    _ROUTE_PREFIX,
    _ROUTER_BGP,
    IosxrFaultOpsBase,
)

_NEIGHBOR_BLOCK = re.compile(r"^ neighbor (\S+)\n(.*?)^ !$", re.MULTILINE | re.DOTALL)


def _advertises_local(output: str, prefix: str) -> bool:
    """Whether ``advertised neighbor <peer> summary`` lists ``prefix`` from Local."""
    return any(
        line.split()[:1] == [prefix] and line.split()[2:3] == ["Local"]
        for line in output.splitlines()
    )


class IosxrBgpMixin(IosxrFaultOpsBase):
    """BGP session, route origination, policy, and transport filter ops for IOS XR."""

    def bgp_asn(self) -> int:
        asn, _ = parse_iosxr_bgp_summary(self._show("show bgp summary"))
        if asn is None:
            raise ValueError("IOS XR BGP summary omitted the local AS number")
        return asn

    def bgp_prefix_paths(self, prefix: str) -> list[dict]:
        prefix = str(ipaddress.IPv4Network(prefix))
        return iosxr_bgp_prefix_paths(
            self._show(f"show bgp ipv4 unicast {prefix}"), prefix
        )

    def bgp_table(self) -> dict[str, list[dict]]:
        prefixes = iosxr_bgp_table_prefixes(self._show("show bgp ipv4 unicast"))
        return {prefix: self.bgp_prefix_paths(prefix) for prefix in prefixes}

    def set_bgp_asn(self, asn: int) -> None:
        current = self.bgp_asn()
        if current == asn:
            return
        config = self._show("show running-config router bgp")
        rebuilt = rewrite_router_bgp_asn(config, current, asn)
        self._apply(f"no router bgp {current}")
        self._apply(*rebuilt)

    def bgp_networks(self) -> list[str]:
        return bgp_networks(self._show("show running-config router bgp"))

    def withdraw_bgp_network(self, prefix: str) -> None:
        self._apply(
            f"router bgp {self.bgp_asn()}",
            " address-family ipv4 unicast",
            f"  no network {ipaddress.ip_network(prefix)}",
            " !",
            "!",
        )

    def bgp_established_peers(self) -> set[str]:
        _, peers = parse_iosxr_bgp_summary(self._show("show bgp summary"))
        return {peer for peer, state in peers.items() if state.established}

    def reset_bgp_session(self, peer: str) -> None:
        self._show(f"clear bgp {ipaddress.ip_address(peer)}")

    def bgp_received_prefix_count(self, peer: str) -> int:
        output = self._show("show bgp ipv4 unicast summary")
        for line in output.splitlines():
            fields = line.split()
            if fields[:1] == [str(ipaddress.IPv4Address(peer))]:
                return (
                    int(fields[-1].rstrip("!"))
                    if fields[-1].rstrip("!").isdigit()
                    else 0
                )
        raise ValueError(f"IOS XR omitted BGP peer {peer}")

    def bgp_accepted_prefix_count(self, peer: str) -> int:
        return self.bgp_received_prefix_count(peer)

    def bgp_prefix_limit(self, peer: str) -> int | None:
        peers = dict(
            _NEIGHBOR_BLOCK.findall(self._show("show running-config router bgp"))
        )
        match = re.search(r"^   maximum-prefix (\d+)\b", peers.get(peer, ""), re.M)
        return int(match[1]) if match else None

    def set_bgp_prefix_limit(self, peer: str, limit: int) -> None:
        self._apply(
            f"router bgp {self.bgp_asn()}",
            f" neighbor {ipaddress.IPv4Address(peer)}",
            "  address-family ipv4 unicast",
            f"   maximum-prefix {int(limit)}",
            "  !",
            " !",
            "!",
        )

    def bgp_prefix_limit_exceeded(self, peer: str) -> bool:
        output = self._show(f"show bgp neighbor {ipaddress.IPv4Address(peer)}")
        return "peer had exceeded the max. no. of prefixes configured" in output.lower()

    def bgp_last_notification(self, peer: str) -> str | None:
        output = self._show(f"show bgp neighbor {ipaddress.IPv4Address(peer)}")
        match = re.search(
            r"Time since last notification received from neighbor:[^\n]*\n"
            r"(.*?)(?=\n\s*(?:Time since|Notification data|Last reset)|\Z)",
            output,
            re.I | re.S,
        )
        return match[1].strip() if match else None

    def permit_bgp_prefixes(self, prefix: str, length: int) -> None:
        config = self.save_config()
        policies = {
            policy.split()[1]
            for lines in self._ebgp_policies().values()
            for policy in lines
        }
        lines = []
        for name, body in re.findall(
            r"^route-policy (\S+)\n(.*?)^end-policy", config, re.M | re.S
        ):
            if name in policies:
                lines += [
                    f"route-policy {name}",
                    f" if destination in ({ipaddress.ip_network(prefix)} eq {int(length)}) then",
                    "  pass",
                    " else",
                    *body.splitlines(),
                    " endif",
                    "end-policy",
                    "!",
                ]
        # A router with no bound eBGP policy filters nothing to open.
        if lines:
            self._apply(*lines)

    def advertise_bgp_prefixes(self, prefixes: list[str]) -> None:
        self._apply(
            "router static",
            " address-family ipv4 unicast",
            *(f"  {ipaddress.ip_network(prefix)} Null0" for prefix in prefixes),
            " !",
            "!",
            f"router bgp {self.bgp_asn()}",
            " address-family ipv4 unicast",
            *(f"  network {ipaddress.ip_network(prefix)}" for prefix in prefixes),
            " !",
            "!",
        )

    def has_bgp_route(self, prefix: str) -> bool:
        return bool(self.bgp_prefix_paths(prefix))

    def set_bgp_password(self, peer: str, password: str | None) -> None:
        peer = str(ipaddress.ip_address(peer))
        self._apply(
            f"router bgp {self.bgp_asn()}",
            f" neighbor {peer}",
            f"  password clear {password}" if password is not None else "  no password",
            " !",
            "!",
        )

    def bgp_password_configured(self, peer: str) -> bool:
        peers = dict(
            _NEIGHBOR_BLOCK.findall(self._show("show running-config router bgp"))
        )
        return bool(re.search(r"^  password .+$", peers.get(peer, ""), re.M))

    def bgp_received_prefixes(self, peer: str) -> set[str]:
        output = self._show(
            f"show bgp ipv4 unicast neighbors {ipaddress.ip_address(peer)} routes"
        )
        if not output.strip():
            raise ValueError(f"Unreadable BGP routes on {self.node!r}")
        return set(re.findall(r"\d+\.\d+\.\d+\.\d+/\d+", output))

    def remote_bgp_prefixes(self) -> list[str]:
        return sorted(
            match[2]
            for match in _ROUTE_PREFIX.finditer(self._show("show route ipv4 bgp"))
            if match[1] == "B"
        )

    def originate_bgp_prefix(self, prefix: str) -> None:
        net = ipaddress.ip_network(prefix, strict=False)
        address = net.network_address if net.prefixlen >= 31 else next(net.hosts())
        # XR keeps one primary address per interface, so the prefix needs a
        # loopback that does not already hold the router's own.
        used = set(
            re.findall(
                r"^interface (Loopback\d+)$",
                self._show("show running-config interface"),
                re.M,
            )
        )
        loopback = next(
            name for n in itertools.count(1) if (name := f"Loopback{n}") not in used
        )
        # The router answers for the prefix, as FRR's local route does, and a
        # BGP network statement sources it from that connected route.
        self._apply(
            f"interface {loopback}",
            f" ipv4 address {address} {net.netmask}",
            "!",
            f"router bgp {self.bgp_asn()}",
            " address-family ipv4 unicast",
            f"  network {net}",
            " !",
            "!",
        )

    def bgp_advertised_to(self, prefix: str) -> list[str]:
        # Only the router's own origination counts, not a path it relays.
        return sorted(
            peer
            for peer in self.bgp_established_peers()
            if _advertises_local(
                self._show(f"show bgp ipv4 unicast advertised neighbor {peer} summary"),
                prefix,
            )
        )

    def _ebgp_neighbors(self) -> list[tuple[str, str]]:
        """Neighbor blocks whose remote AS differs from the local AS."""
        config = self._show("show running-config router bgp")
        local = _ROUTER_BGP.search(config)
        return [
            (peer, body)
            for peer, body in _NEIGHBOR_BLOCK.findall(config)
            if local
            and (remote := re.search(r"^  remote-as (\d+)$", body, re.M))
            and remote[1] != local[1]
        ]

    def _ebgp_policies(self) -> dict[str, list[str]]:
        """eBGP neighbor -> its IPv4 unicast ``route-policy`` lines."""
        policies = {}
        for peer, body in self._ebgp_neighbors():
            unicast = re.search(
                r"^  address-family ipv4 unicast\n(.*?)^  !$", body, re.M | re.S
            )
            policies[peer] = re.findall(
                r"^   (route-policy \S+ (?:in|out))$",
                unicast[1] if unicast else "",
                re.MULTILINE,
            )
        return policies

    def drop_bgp_session_policy(self, peer: str | None = None) -> None:
        # XR follows RFC 8212: an eBGP session without a policy exchanges no
        # routes, and the session itself stays up.
        lines = [f"router bgp {self.bgp_asn()}"]
        bindings = self._ebgp_policies()
        if peer is not None:
            peer = str(ipaddress.IPv4Address(peer))
            bindings = {peer: bindings[peer]}
        for neighbor, policies in bindings.items():
            if policies:
                lines += [f" neighbor {neighbor}", "  address-family ipv4 unicast"]
                lines += [f"   no {policy}" for policy in policies]
                lines += ["  !", " !"]
        self._apply(*lines, "!")

    def bgp_session_policy_dropped(self, peer: str | None = None) -> bool:
        if re.search(
            r"^ bgp unsafe-ebgp-policy$",
            self._show("show running-config router bgp"),
            re.M,
        ):
            return False
        policies = self._ebgp_policies()
        if peer is not None:
            return peer in policies and not policies[peer]
        return bool(policies) and not any(policies.values())

    def restore_bgp_session_policy(self, saved: str, peer: str) -> bool:
        peer = str(ipaddress.IPv4Address(peer))
        body = dict(_NEIGHBOR_BLOCK.findall(saved))[peer]
        unicast = re.search(
            r"^  address-family ipv4 unicast\n(.*?)^  !$", body, re.M | re.S
        )
        wanted = re.findall(
            r"^   (route-policy \S+ (?:in|out))$", unicast[1] if unicast else "", re.M
        )
        current = self._ebgp_policies()[peer]
        self._apply(
            f"router bgp {self.bgp_asn()}",
            f" neighbor {peer}",
            "  address-family ipv4 unicast",
            *(f"   no {line}" for line in current if line not in wanted),
            *(f"   {line}" for line in wanted),
            "  !",
            " !",
            "!",
        )
        return set(self._ebgp_policies()[peer]) == set(wanted)

    def enable_bgp_ttl_security(self) -> None:
        # IOS XR accepts ttl-security only on external neighbors.
        peers = self._ebgp_neighbors()
        if not peers:
            raise ValueError(f"No eBGP neighbors on {self.node!r}")
        lines = [f"router bgp {self.bgp_asn()}"]
        for peer, _ in peers:
            lines += [f" neighbor {peer}", "  ttl-security", " !"]
        self._apply(*lines, "!")
        self._show("clear bgp *")

    def bgp_ttl_secured_neighbors(self) -> set[str]:
        return {
            peer
            for peer, body in self._ebgp_neighbors()
            if re.search(r"^  ttl-security$", body, re.M)
        }

    def bgp_ttl_security_enabled(self) -> bool:
        peers = self._ebgp_neighbors()
        return bool(peers) and all(
            re.search(r"^  ttl-security$", body, re.M) for _, body in peers
        )

    def block_bgp_transport(self) -> None:
        lines = [
            f"ipv4 access-list {_FILTER_ACL}",
            " 10 deny tcp any any eq bgp",
            " 20 deny tcp any eq bgp any",
            " 30 permit ipv4 any any",
            "!",
        ]
        for interface, _address in self._addressed_interfaces():
            lines += [
                f"interface {interface}",
                f" ipv4 access-group {_FILTER_ACL} ingress",
                f" ipv4 access-group {_FILTER_ACL} egress",
                "!",
            ]
        self._apply(*lines)
        # Drop the sessions now instead of after the hold timer, as FRR's
        # ``clear ip bgp *`` does; the filter keeps them down.
        self._show("clear bgp *")

    def bgp_transport_blocked(self) -> bool:
        acl = self._show(f"show running-config ipv4 access-list {_FILTER_ACL}")
        denies = all(
            re.search(rf"\bdeny tcp any {ports}", acl)
            for ports in (r"any eq (bgp|179)\b", r"eq (bgp|179) any\b")
        )
        applied = self._show("show running-config interface")
        return denies and all(
            f"ipv4 access-group {_FILTER_ACL} {direction}" in applied
            for direction in ("ingress", "egress")
        )

    def reset_bgp(self) -> None:
        self._show("clear bgp *")
