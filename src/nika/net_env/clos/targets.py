"""Probe paths shared by the Clos fabrics."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from nika.failures.support.benchmark_targets import InjectTargetContext
    from nika.net_env.clos.design import ClosFabricModel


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
