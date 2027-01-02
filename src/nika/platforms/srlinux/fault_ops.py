"""Nokia SR Linux provider for failure operations on Containerlab routers."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from nika.platforms.fault_ops_facets import OspfNeighbor, RouterFaultOps
from nika.platforms.srlinux.common import srl_instance, srl_json, srl_linux_intf
from nika.utils.errors import RuntimeCapabilityError

_SRL_PASSWORD_RE = re.compile(
    r"^set / network-instance default protocols bgp neighbor (\S+) authentication password \S+",
    re.MULTILINE,
)


def parse_srl_isis_hello_authentication(instance: dict) -> dict[str, str]:
    """Read hello authentication modes on non-passive SR Linux IS-IS interfaces."""
    circuits: dict[str, str] = {}
    for interface in instance.get("interface", []):
        if interface.get("passive", False):
            continue
        auth = {
            **instance.get("authentication", {}),
            **interface.get("authentication", {}),
        }
        mode = auth.get("key", {}).get("crypto-algorithm") or (
            "keychain" if auth.get("keychain") else None
        )
        hello = auth.get("hello-authentication", {})
        circuits[srl_linux_intf(interface["interface-name"])] = (
            "md5"
            if mode == "hmac-md5"
            and hello.get("generate")
            and hello.get("check-received") == "strict"
            else (mode or "none")
        )
    return circuits


class SrLinuxFaultOps(RouterFaultOps):
    """Failure operations provider for Nokia SR Linux routers."""

    profile = "nokia_srlinux"

    def _api(self) -> Any:
        api = getattr(self.runtime, "lab_api", None)
        if api is None or not hasattr(api, "srl_exec_cli"):
            raise RuntimeCapabilityError(
                "SR Linux operations require a Containerlab adapter."
            )
        return api

    # BGP operations

    def bgp_asn(self) -> int:
        api = self._api()
        return api.srl_get_bgp_as(self.node)

    def set_bgp_asn(self, asn: int) -> None:
        self._api().srl_configure(
            self.node,
            f"/network-instance default protocols bgp autonomous-system {asn}",
        )

    def bgp_established_peers(self) -> set[str]:
        return {
            peer
            for peer, row in self._api().srl_bgp_neighbors(self.node).items()
            if row["state"] == "established"
        }

    def reset_bgp_session(self, peer: str) -> None:
        self._api().srl_exec_cli(
            self.node,
            f"tools network-instance default protocols bgp neighbor {peer} reset-peer",
        )

    def bgp_password_configured(self, peer: str) -> bool:
        config = self._api().srl_exec_cli(
            self.node, "info flat from running network-instance default protocols bgp"
        )
        return peer in _SRL_PASSWORD_RE.findall(config)

    def set_bgp_password(self, peer: str, password: str | None) -> None:
        path = f"/network-instance default protocols bgp neighbor {peer} authentication"
        self._api().srl_configure(
            self.node,
            f"{path} password {password}" if password else f"delete {path} password",
        )

    def bgp_received_prefixes(self, peer: str) -> set[str]:
        return self._api().srl_bgp_received_prefixes(self.node, peer)

    # OSPF operations

    def ospf_router_id(self) -> str | None:
        instance = self._api().srl_protocol_instance(self.node, "ospf")
        return instance.get("router-id")

    def set_ospf_router_id(self, router_id: str) -> None:
        api = self._api()
        instance = api.srl_protocol_instance(self.node, "ospf", state=False)
        api.srl_configure(
            self.node,
            f"/network-instance default protocols ospf instance {instance['name']} router-id {router_id}",
        )

    def ospf_neighbors(self) -> list[OspfNeighbor]:
        return [
            OspfNeighbor(
                router_id=str(row["router_id"]),
                address=str(row["address"]),
                interface=str(row["iface"]),
                state=str(row["state"]),
            )
            for row in self._api().srl_ospf_neighbors(self.node)
        ]

    def ospf_interface_neighbor_full(self, interface: str) -> bool:
        return any(
            n.interface == interface and n.state.lower().startswith("full")
            for n in self.ospf_neighbors()
        )

    def ospf_routes(self) -> set[str]:
        return set(self._api().srl_routes(self.node, "ospf"))

    # IS-IS operations

    def isis_level(self) -> str:
        instance = self._api().srl_protocol_instance(self.node, "isis")
        level = {"L1": "level-1", "L2": "level-2-only", "L1L2": "level-1-2"}.get(
            instance["level-capability"]
        )
        if level is None:
            raise RuntimeCapabilityError(
                f"Unsupported SR Linux IS-IS level-capability: {instance['level-capability']!r}"
            )
        return level

    def set_isis_level(
        self, level: str, *, saved_config: Sequence[str] | None = None
    ) -> tuple[str, ...]:
        api = self._api()
        instance = api.srl_protocol_instance(self.node, "isis", state=False)
        mode = {"level-1": "L1", "level-2-only": "L2", "level-1-2": "L1L2"}[level]
        base = f"/network-instance default protocols isis instance {instance['name']}"
        old_number = 2 if level == "level-1" else 1
        paths = [
            base,
            *(
                f"{base} interface {i['interface-name']}"
                for i in instance["interface"]
                if any(row["level-number"] == old_number for row in i.get("level", []))
            ),
        ]
        commands = [f"delete {path} level {old_number}" for path in paths]
        captured: tuple[str, ...] = ()
        if level == "level-1":
            flat = api.srl_exec_cli(self.node, f"info flat from running {base}")
            captured = tuple(
                line.removeprefix("set ")
                for line in flat.splitlines()
                if line.startswith("set /") and " level 2 " in line
            )
            commands.extend(line.replace(" level 2 ", " level 1 ") for line in captured)
        elif saved_config:
            commands.extend(saved_config)
        api.srl_configure(self.node, *commands, f"{base} level-capability {mode}")
        return captured

    def isis_hello_authentication(self) -> dict[str, str]:
        instance = self._api().srl_protocol_instance(self.node, "isis", state=False)
        return parse_srl_isis_hello_authentication(instance)

    def set_isis_hello_password(self, password: str | None) -> None:
        api = self._api()
        instance = api.srl_protocol_instance(self.node, "isis", state=False)
        base = f"/network-instance default protocols isis instance {instance['name']}"
        commands: list[str] = []
        for interface in instance.get("interface", []):
            if interface.get("passive", False):
                continue
            path = f"{base} interface {interface['interface-name']} authentication"
            if password:
                commands.extend(
                    [
                        f"{path} key crypto-algorithm hmac-md5",
                        f"{path} key auth-password {password}",
                        f"{path} hello-authentication generate true",
                        f"{path} hello-authentication check-received strict",
                    ]
                )
            else:
                commands.append(f"delete {path}")
        if not commands:
            raise RuntimeCapabilityError(
                f"No active IS-IS interfaces found on {self.node!r}."
            )
        api.srl_configure(self.node, *commands)

    # Interface / addressing helpers

    def ipv4_addresses(self) -> set[str]:
        out = self.runtime.exec(
            self.node,
            "ip netns exec srbase-default ip -4 -o addr show 2>/dev/null || true",
            timeout=15,
        )
        return {
            addr
            for addr in re.findall(r"inet (\d+\.\d+\.\d+\.\d+)/", out)
            if not addr.startswith("127.")
        }

    # Static helpers exposed for callers reading raw JSON
    parse_json = staticmethod(srl_json)
    parse_instance = staticmethod(srl_instance)


FAULT_OPS = SrLinuxFaultOps
