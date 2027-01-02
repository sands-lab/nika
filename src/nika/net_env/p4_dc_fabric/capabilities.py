"""P4FabricCapability implementation for p4_dc_fabric."""

from __future__ import annotations

import ipaddress
from typing import TYPE_CHECKING, Any

from nika.net_env.clos.design import build_clos_fabric_model
from nika.net_env.p4_dc_fabric.fabric_manager.intent import build_forwarding_intent

if TYPE_CHECKING:
    from nika.net_env.targets import InjectTargetContext


class P4FabricAdapter:
    """Capability adapter exposing P4 Clos fabric operations to failures."""

    def __init__(self, env: Any) -> None:
        self._env = env

    def build_intent(self) -> dict[str, Any]:
        return build_forwarding_intent(self._env.model)

    def probe_victim_ip(self, intent: dict[str, Any]) -> str:
        topo_size = intent.get("topo_size", "s")
        model = build_clos_fabric_model(topo_size)
        observer = model.client_endpoints()[0]
        victim = next(
            web for web in model.web_endpoints() if web.leaf_id != observer.leaf_id
        )
        return victim.ip

    def table_entry_options(self, ctx: InjectTargetContext) -> list[dict[str, str]]:
        model = self._env.model
        rows = []
        for client in model.client_endpoints():
            _, web, _ = model.probe_endpoints(client.name)
            rows.append(
                {
                    "host_name": f"leaf_{client.leaf_id}",
                    "observer_device": client.name,
                    "probe_dst_ip": web.ip,
                }
            )
        return rows

    def table_entry_prefix(
        self, intent: dict[str, Any], switch: str, dst_ip: str | None = None
    ) -> str | None:
        target_ip = dst_ip or self.probe_victim_ip(intent)
        addr = ipaddress.ip_address(target_ip)
        entries = intent["switches"][switch].get("ipv4_lpm") or []
        best: str | None = None
        best_len = -1
        for entry in entries:
            network = ipaddress.ip_network(str(entry["prefix"]), strict=False)
            if addr in network and int(network.prefixlen) > best_len:
                best = str(entry["prefix"])
                best_len = int(network.prefixlen)
        return best

    def misconfig_group_id(
        self, intent: dict[str, Any], switch: str, prefix: str
    ) -> int | None:
        entries = intent["switches"][switch].get("ipv4_lpm") or []
        for entry in entries:
            if str(entry["prefix"]) != prefix and entry.get("kind") == "local_host":
                return int(entry["group_id"])
        for entry in entries:
            if str(entry["prefix"]) != prefix and entry.get("group_id") is not None:
                return int(entry["group_id"])
        return None

    def incast_target(self, receiver: str) -> dict[str, str]:
        model = self._env.model
        victim = next(w for w in model.web_endpoints() if w.name == receiver)
        observer = next(
            c for c in model.client_endpoints() if c.leaf_id != victim.leaf_id
        )
        return {
            "host_name": victim.name,
            "probe_dst_ip": victim.ip,
            "observer_device": observer.name,
        }
