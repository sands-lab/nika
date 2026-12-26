"""FRR provider for failure operations on Kathara FRR routers."""

from __future__ import annotations

import ipaddress
import json
import re
import shlex
from collections.abc import Sequence

from nika.platforms.fault_ops_facets import OspfNeighbor, RouterFaultOps
from nika.platforms.frr.common import (
    bgp_neighbors_by_instance,
    frr_config_command,
    frr_save_config,
    parse_frr_isis_hello_authentication,
    router_lsa_origins,
)
from nika.utils.errors import RuntimeCapabilityError
from nika.utils.trace_events import is_timeout_output

_ISIS_ROUTER_RE = re.compile(r"^router isis (\S+)\s*$", re.MULTILINE)
_METRIC_STYLE_RE = re.compile(r"^\s*metric-style (\S+)\s*$", re.MULTILINE)
_IS_TYPE_RE = re.compile(r"^\s*is-type (\S+)\s*$", re.MULTILINE)
_GTSM_HOPS = 1


def _isis_block(config: str) -> str:
    match = re.search(r"^router isis \S+\b.*?(?=^\S)", config + "\n!", re.M | re.S)
    return match.group(0) if match else ""


def _isis_process(config: str) -> str | None:
    match = _ISIS_ROUTER_RE.search(config)
    return match[1] if match else None


def _import_prefix_ranges(config: str) -> dict[str, tuple[str, int]]:
    imports = set(re.findall(r"^\s+neighbor \S+ route-map (\S+) in$", config, re.M))
    names = {
        name
        for policy, body in re.findall(
            r"^route-map (\S+) permit \d+\n(.*?)(?=^route-map |^!|\Z)",
            config,
            re.M | re.S,
        )
        if policy in imports
        for name in re.findall(
            r"^[ \t]+match ip address prefix-list (\S+)$", body, re.M
        )
    }
    ranges: dict[str, tuple[str, int]] = {}
    for name in sorted(names):
        entries = re.findall(rf"^ip prefix-list {re.escape(name)} (.*)$", config, re.M)
        if len(entries) != 1:
            continue
        match = re.fullmatch(
            r"seq \d+ permit (\d+\.\d+\.\d+\.\d+/\d+)(?: le (\d+))?", entries[0]
        )
        if match:
            network = ipaddress.ip_network(match[1])
            ranges[name] = (str(network), int(match[2] or network.prefixlen))
    return ranges


class FrrFaultOps(RouterFaultOps):
    """Failure operations provider for FRR (``vtysh``) routers."""

    profile = "frr"

    def _exec(self, command: str, timeout: float = 30) -> str:
        return self.runtime.exec(self.node, command, timeout=timeout)

    def _running(self) -> str:
        output = self._exec("vtysh -c 'show running-config'")
        if not output.strip() or is_timeout_output(output):
            raise RuntimeError(f"Cannot read the FRR configuration on {self.node!r}")
        return output

    def frr_shell(self, command: str) -> str:
        return self._exec(command)

    def save_config(self) -> str:
        return self._running()

    # BGP operations

    def bgp_asn(self) -> int:
        summary = self._exec("vtysh -c 'show bgp summary json' 2>/dev/null")
        match = re.search(r'"as"\s*:\s*(\d+)', summary)
        if match:
            return int(match.group(1))
        running = self._running()
        match = re.search(r"^router bgp (\d+)\b", running, re.M)
        if match:
            return int(match.group(1))
        raise RuntimeCapabilityError(f"No BGP ASN configured on {self.node!r}.")

    def bgp_established_peers(self) -> set[str]:
        raw = self._exec("vtysh -c 'show bgp neighbors json'")
        data = json.loads(raw)
        return {
            peer
            for peer, state in data.items()
            if isinstance(state, dict) and state.get("bgpState") == "Established"
        }

    def reset_bgp_session(self, peer: str) -> None:
        self._exec(f"vtysh -c 'clear bgp {peer}'")

    def reset_bgp(self) -> None:
        self._exec("vtysh -c 'clear bgp *' -c 'clear bgp vrf all *' >/dev/null 2>&1")

    def bgp_password_configured(self, peer: str) -> bool:
        config = self._exec("vtysh -c 'show running-config'")
        return bool(
            re.search(rf"^ neighbor {re.escape(peer)} password .+$", config, re.M)
        )

    def set_bgp_password(self, peer: str, password: str | None) -> None:
        config = self._exec("vtysh -c 'show running-config'")
        block = next(
            (
                b
                for b, peers in bgp_neighbors_by_instance(config).items()
                if peer in peers and " vrf " not in b
            ),
            None,
        )
        if block is None:
            raise RuntimeCapabilityError(
                f"No default-instance BGP neighbor {peer!r} on {self.node!r}."
            )
        command = (
            f"neighbor {peer} password {password}"
            if password is not None
            else f"no neighbor {peer} password"
        )
        output = self._exec(frr_config_command(block, command))
        if "%" in output or "Error" in output:
            raise RuntimeCapabilityError(
                f"BGP password command failed on {self.node!r}: {output}"
            )
        frr_save_config(self.runtime, self.node)

    def bgp_received_prefixes(self, peer: str) -> set[str]:
        raw = self._exec(
            f"vtysh -c 'show bgp ipv4 unicast neighbors {peer} routes json'"
        )
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("routes"), dict):
            raise ValueError(f"Unreadable BGP routes on {self.node!r}: {data}")
        return set(data["routes"])

    def remote_bgp_prefixes(self) -> list[str]:
        raw = self._exec("vtysh -c 'show bgp ipv4 unicast json'")
        table = json.loads(raw)
        return sorted(
            prefix
            for prefix, paths in (table.get("routes") or {}).items()
            if any(path.get("path", "").strip() for path in paths)
        )

    def bgp_import_prefix_ranges(self) -> dict[str, tuple[str, int]]:
        return _import_prefix_ranges(self._exec("vtysh -c 'show running-config'"))

    def set_bgp_import_prefix_range(
        self, name: str, prefix: str, maximum_length: int
    ) -> None:
        config = self._exec("vtysh -c 'show running-config'")
        entry = re.search(
            rf"^ip prefix-list {re.escape(name)} seq (\d+) permit {re.escape(prefix)}(?: le \d+)?$",
            config,
            re.M,
        )
        if not entry:
            raise RuntimeCapabilityError(
                f"Import filter {name!r} is absent on {self.node}"
            )
        suffix = (
            f" le {maximum_length}"
            if maximum_length > ipaddress.ip_network(prefix).prefixlen
            else ""
        )
        result = self._exec(
            frr_config_command(
                f"ip prefix-list {name} seq {entry[1]} permit {prefix}{suffix}"
            )
        )
        if "%" in result:
            raise RuntimeError(f"FRR rejected the prefix-list update: {result}")
        frr_save_config(self.runtime, self.node)
        self._exec("vtysh -c 'clear bgp * soft in'")

    def enable_bgp_ttl_security(self) -> None:
        config = self._exec("vtysh -c 'show running-config' 2>/dev/null")
        groups = bgp_neighbors_by_instance(config)
        if not groups:
            raise RuntimeCapabilityError(f"{self.node!r} has no BGP neighbors.")
        for block, neighbors in groups.items():
            self._exec(
                frr_config_command(
                    block,
                    *(
                        f"neighbor {neighbor} ttl-security hops {_GTSM_HOPS}"
                        for neighbor in neighbors
                    ),
                )
            )
        frr_save_config(self.runtime, self.node)
        self.reset_bgp()

    def disable_bgp_ttl_security(self) -> None:
        """Remove one-hop GTSM from every FRR BGP neighbor and reset sessions."""
        config = self._exec("vtysh -c 'show running-config' 2>/dev/null")
        for block, neighbors in bgp_neighbors_by_instance(config).items():
            self._exec(
                frr_config_command(
                    block,
                    *(
                        f"no neighbor {neighbor} ttl-security hops {_GTSM_HOPS}"
                        for neighbor in neighbors
                    ),
                )
            )
        frr_save_config(self.runtime, self.node)
        self.reset_bgp()

    def bgp_ttl_secured_neighbors(self) -> set[str]:
        config = self._exec("vtysh -c 'show running-config' 2>/dev/null")
        return set(
            re.findall(
                rf"^\s+neighbor (\S+) ttl-security hops {_GTSM_HOPS}$", config, re.M
            )
        )

    def bgp_ttl_security_enabled(self) -> bool:
        config = self._exec("vtysh -c 'show running-config' 2>/dev/null")
        neighbors = {
            n for group in bgp_neighbors_by_instance(config).values() for n in group
        }
        secured = set(
            re.findall(
                rf"^\s+neighbor (\S+) ttl-security hops {_GTSM_HOPS}$", config, re.M
            )
        )
        return bool(neighbors) and neighbors <= secured

    # OSPF operations

    def ospf_router_id(self) -> str | None:
        raw = self._exec("vtysh -c 'show ip ospf json' 2>/dev/null")
        try:
            return json.loads(raw).get("routerId")
        except (ValueError, AttributeError):
            return None

    def ospf_router_lsa_ids(self) -> set[str]:
        origins = router_lsa_origins(self._exec("vtysh -c 'show ip ospf database'"))
        return set().union(*origins.values()) if origins else set()

    def ospf_neighbors(self) -> list[OspfNeighbor]:
        raw = self._exec("vtysh -c 'show ip ospf neighbor json'")
        neighbors = json.loads(raw).get("neighbors")
        if not isinstance(neighbors, dict):
            raise ValueError(f"Unreadable OSPF neighbors on {self.node!r}")
        result: list[OspfNeighbor] = []
        for router_id, entries in neighbors.items():
            for entry in entries if isinstance(entries, list) else [entries]:
                if not isinstance(entry, dict):
                    continue
                iface = str(entry.get("ifaceName", "")).split(":")[0]
                result.append(
                    OspfNeighbor(
                        router_id=str(router_id),
                        address=str(entry.get("ifaceAddress", "")),
                        interface=iface,
                        state=str(entry.get("nbrState", "")),
                    )
                )
        return result

    def ospf_interface_neighbor_full(self, interface: str) -> bool:
        return any(
            n.interface == interface and n.state.lower().startswith("full")
            for n in self.ospf_neighbors()
        )

    def ospf_routes(self) -> set[str]:
        raw = self._exec("vtysh -c 'show ip route ospf json'")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError(f"Unreadable OSPF routes on {self.node!r}")
        return {
            prefix
            for prefix, routes in data.items()
            if isinstance(routes, list)
            and any(isinstance(r, dict) and r.get("selected") for r in routes)
        }

    # IS-IS operations

    def isis_metric_style(self) -> str:
        config = self._exec("vtysh -c 'show running-config' 2>/dev/null")
        block = _isis_block(config)
        if not block:
            raise RuntimeCapabilityError(f"IS-IS is not running on {self.node!r}.")
        match = _METRIC_STYLE_RE.search(block)
        return match[1] if match else "wide"

    def set_isis_metric_style(self, style: str) -> None:
        config = self._exec("vtysh -c 'show running-config' 2>/dev/null")
        process = _isis_process(config)
        if not process:
            raise RuntimeCapabilityError(f"IS-IS is not running on {self.node!r}.")
        self._exec(
            frr_config_command(f"router isis {process}", f"metric-style {style}")
        )
        frr_save_config(self.runtime, self.node)

    def isis_level(self) -> str:
        config = self._exec("vtysh -c 'show running-config' 2>/dev/null")
        match = _IS_TYPE_RE.search(_isis_block(config))
        if not match:
            raise RuntimeCapabilityError(
                f"IS-IS is-type is not configured on {self.node!r}."
            )
        return match[1]

    def set_isis_level(
        self, level: str, *, saved_config: Sequence[str] | None = None
    ) -> tuple[str, ...]:
        del saved_config
        config = self._exec("vtysh -c 'show running-config' 2>/dev/null")
        process = _isis_process(config)
        if not process:
            raise RuntimeCapabilityError(f"IS-IS is not running on {self.node!r}.")
        self._exec(frr_config_command(f"router isis {process}", f"is-type {level}"))
        frr_save_config(self.runtime, self.node)
        return ()

    def isis_hello_authentication(self) -> dict[str, str]:
        config = self._exec("vtysh -c 'show running-config' 2>/dev/null")
        return parse_frr_isis_hello_authentication(config)

    def set_isis_hello_password(self, password: str | None) -> None:
        circuits = self.isis_hello_authentication()
        if not circuits:
            raise RuntimeCapabilityError(
                f"No active IS-IS interfaces found on {self.node!r}."
            )
        lines: list[str] = []
        for interface in sorted(circuits):
            lines.extend(
                [
                    f"interface {interface}",
                    f"isis password md5 {password}" if password else "no isis password",
                    "exit",
                ]
            )
        self._exec(frr_config_command(*lines))
        frr_save_config(self.runtime, self.node)

    # Interface / kernel helpers

    def ipv4_addresses(self) -> set[str]:
        out = self._exec("ip -4 -o addr show 2>/dev/null || true")
        return {
            addr
            for addr in re.findall(r"inet (\d+\.\d+\.\d+\.\d+)/", out)
            if not addr.startswith("127.")
        }

    def check_tcp_md5_support(self) -> None:
        """Verify the container kernel supports TCP_MD5SIG before mutating."""
        script = (
            "import socket,struct; s=socket.socket(); "
            "addr=struct.pack('HH4s8s',socket.AF_INET,0,socket.inet_aton('127.0.0.2'),b'\\0'*8); "
            "s.setsockopt(socket.IPPROTO_TCP,14,addr+b'\\0'*112+"
            "struct.pack('BBHi',0,0,4,0)+b'q83z'+b'\\0'*76); print('TCP_MD5SIG_OK')"
        )
        output = self._exec(f"python3 -c {shlex.quote(script)}")
        if "TCP_MD5SIG_OK" not in output:
            raise RuntimeCapabilityError(
                f"TCP_MD5SIG is unavailable on {self.node!r}: {output}"
            )


FAULT_OPS = FrrFaultOps
