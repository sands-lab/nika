"""Probe paths shared by the Clos fabrics."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from nika.net_env.capabilities import ManagedArchiveCatalog

if TYPE_CHECKING:
    from nika.net_env.clos.design import ClosFabricModel
    from nika.net_env.targets import InjectTargetContext


class ClosWebTierAdapter:
    """WebTierCapability adapter shared by Clos fabrics (dc_clos, p4_dc_fabric, sdn_l3_clos)."""

    def __init__(
        self,
        model: ClosFabricModel[Any],
        *,
        receiver_stress_cpus: str | None = None,
        receiver_uses_probe_peer: bool = False,
    ) -> None:
        self._model = model
        self._receiver_stress_cpus = receiver_stress_cpus
        self._receiver_uses_probe_peer = receiver_uses_probe_peer

    @property
    def managed_archive_catalog(self) -> ManagedArchiveCatalog | None:
        return None

    def server_dns_name(self, host_name: str) -> str:
        return host_name

    def sender_contention_target(
        self, ctx: InjectTargetContext, web_pool: list[str]
    ) -> dict[str, str] | None:
        del web_pool
        webs = self._model.web_endpoints()
        if not webs:
            return None
        web = ctx.rng.choice(webs)
        client = ctx.rng.choice(
            [c for c in self._model.client_endpoints() if c.leaf_id != web.leaf_id]
        ).name
        return {
            "host_name": web.name,
            "client_host": client,
            "dst_ip": web.ip,
            "small_url": f"http://{web.ip}/small.bin",
            "large_url": f"http://{web.ip}/large.bin",
            "cpu_quota": "0.05",
            "stress_cpus": "16",
            "duration": "3600",
        }

    def fill_sender_endpoints(self, params: Any) -> Any:
        webs = list(self._model.web_endpoints())
        clients = list(self._model.client_endpoints())
        if not webs:
            return params
        web = next((w for w in webs if w.name == params.host_name), webs[0])
        client = next(
            (c for c in clients if getattr(c, "leaf_id", None) != web.leaf_id),
            clients[0] if clients else None,
        )
        updates: dict[str, object] = {}
        if params.host_name != web.name:
            updates["host_name"] = web.name
        endpoints = {"client_host", "small_url", "dst_ip"}
        if not endpoints.issubset(params.model_fields_set) or not params.client_host:
            if client is not None:
                updates["client_host"] = client.name
            updates["dst_ip"] = web.ip
            updates["small_url"] = f"http://{web.ip}/small.bin"
            updates["large_url"] = f"http://{web.ip}/large.bin"
        if not updates:
            return params
        resolved = params.model_copy(update=updates)
        # Changing the target on a later parse must recompute derived URLs.
        resolved.model_fields_set.difference_update(
            updates.keys() - params.model_fields_set
        )
        return resolved

    def receiver_contention_target(
        self, ctx: InjectTargetContext, params: dict[str, str]
    ) -> dict[str, str]:
        del ctx
        out = dict(params)
        if self._receiver_uses_probe_peer:
            _, service, _ = self._model.probe_endpoints(out.get("host_name"))
            out["peer_host"] = service.name
            out["large_url"] = f"http://{service.ip}/large.bin"
        if self._receiver_stress_cpus is not None:
            out["stress_cpus"] = self._receiver_stress_cpus
        return out

    def dos_target(self, ctx: InjectTargetContext) -> dict[str, str] | None:
        del ctx
        observer = self._model.client_endpoints()[0]
        victim = next(
            web
            for web in self._model.web_endpoints()
            if web.leaf_id != observer.leaf_id
        )
        attacker = next(
            client
            for client in reversed(self._model.client_endpoints())
            if client.name != observer.name
        )
        return {
            "host_name": victim.name,
            "attacker_device": attacker.name,
            "observer_device": observer.name,
            "probe_url": f"http://{victim.ip}/",
        }

    def rwnd_target(self, ctx: InjectTargetContext) -> dict[str, str] | None:
        del ctx
        return None

    def tls_ca_pem(self) -> tuple[bytes, bytes] | None:
        return None


class ClosTargets[Model: ClosFabricModel[Any]]:
    """Choose endpoints on different leaves and the ports carrying their traffic."""

    model: Model

    def _probe_pair(self, rng):
        clients = self.model.client_endpoints()
        if not clients:
            return None
        observer = rng.choice(clients)
        candidates = [
            web for web in self.model.web_endpoints() if web.leaf_id != observer.leaf_id
        ]
        if not candidates:
            return None
        return observer, rng.choice(candidates)

    def link_probe_target(self, ctx: InjectTargetContext) -> dict[str, str] | None:
        pair = self._probe_pair(ctx.rng)
        if not pair:
            return None
        observer, victim = pair
        return {
            "host_name": observer.name,
            "intf_name": "eth0",
            "probe_dst_ip": victim.ip,
            "observer_device": observer.name,
        }

    def link_corruption_target(self, ctx: InjectTargetContext) -> dict[str, str] | None:
        if not self.model.leaf_spine_links:
            return None
        pair = self._probe_pair(ctx.rng)
        if not pair:
            return None
        observer, victim = pair
        leaf = f"leaf_{victim.leaf_id}"
        port = self.model.port_to_peer(leaf, victim.name)
        if port is None:
            raise ValueError(f"No declared attachment for {victim.name}")
        return {
            "host_name": leaf,
            "intf_name": port.name,
            "probe_dst_ip": victim.ip,
            "observer_device": observer.name,
            "corruption_percentage": "12",
        }

    def link_attachment_target(
        self, ctx: InjectTargetContext, *, detach: bool
    ) -> dict[str, str] | None:
        # The controller connection must survive switch port detachments.
        if detach and ctx.net_env.LINK_TARGETS.detach_at_host:
            return None
        observer, service, _ = self.model.probe_endpoints(ctx.host0)
        return {
            "host_name": observer.name,
            "intf_name": "eth0",
            "observer_device": observer.name,
            "probe_dst_ip": service.ip,
        }
