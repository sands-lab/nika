"""P4 gateway targets selected from the deployed fabric."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nika.failures.support.benchmark_targets import InjectTargetContext
    from nika.net_env.p4_dc_gateway.topology_model import GatewayFabricModel


def gateway_model(net_env) -> GatewayFabricModel | None:
    model = getattr(net_env, "model", None)
    if model is None:
        return None
    from nika.net_env.p4_dc_gateway.topology_model import GatewayFabricModel

    return model if isinstance(model, GatewayFabricModel) else None


def p4_gateway_port_target(
    ctx: InjectTargetContext, *, gateways_only: bool
) -> dict[str, str] | None:
    """Select a service first, then a fabric-facing egress on its path."""
    model = gateway_model(ctx.net_env)
    if model is None:
        return None
    rng = ctx.rng
    rng.choice(model.services)
    if gateways_only:
        target = rng.choice(model.gateways)
        peer = rng.choice(model.spines)
    else:
        target = rng.choice(model.gateways + model.spines)
        candidates = [
            port for port in model.ports[target] if port.role in {"spine", "leaf"}
        ]
        peer = rng.choice(candidates).peer
    port = model.port_to_peer(target, peer)
    assert port is not None
    return {
        "host_name": target,
        "intf_name": port.name,
        "bmv2_port": str(port.bmv2_port),
    }


def p4_port_options(
    ctx: InjectTargetContext, base: dict[str, str], *, gateways_only: bool
) -> list[dict[str, str]]:
    """Enumerate all eligible gateway and spine ports in a stable order."""
    model = gateway_model(ctx.net_env)
    if model is None:
        return []
    nodes = list(model.gateways)
    if not gateways_only:
        nodes += model.spines
    return [
        {
            **base,
            "host_name": node,
            "intf_name": port.name,
            "bmv2_port": str(port.bmv2_port),
        }
        for node in sorted(nodes)
        for port in sorted(model.ports.get(node, []), key=lambda item: item.name)
        if port.role in {"spine", "leaf"}
    ]
