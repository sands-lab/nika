"""RFC 8345-style termination-point and root-cause resource inventory.

Pure topology termination-point helpers live in :mod:`nika.topology.inventory`
and offline scenario loading lives in :mod:`nika.net_env.offline`; both are
re-exported here for callers in ``nika.failures`` and tests.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from nika.failures.rca.models import (
    FaultResource,
    UnresolvedRootCauseError,
    interface_resource,
    k8s_resource,
    link_resource,
    node_resource,
)
from nika.net_env.offline import (
    load_offline_net_env as load_offline_net_env,
)
from nika.net_env.offline import (
    load_session_offline_net_env as load_session_offline_net_env,
)
from nika.runtime.spec import NodeRole
from nika.topology.inventory import (
    canonical_link_name as canonical_link_name,
)
from nika.topology.inventory import (
    first_data_interface as first_data_interface,
)
from nika.topology.inventory import (
    interfaces_for_node as interfaces_for_node,
)
from nika.topology.inventory import (
    iter_link_termination_points as iter_link_termination_points,
)
from nika.topology.inventory import (
    link_peer as link_peer,
)
from nika.topology.inventory import (
    links_at_endpoint as links_at_endpoint,
)
from nika.topology.inventory import (
    parse_endpoint as parse_endpoint,
)
from nika.topology.inventory import (
    resolve_default_intf as resolve_default_intf,
)
from nika.topology.inventory import (
    select_host_interface as select_host_interface,
)
from nika.topology.inventory import (
    snapshot_target_topology as snapshot_target_topology,
)
from nika.topology.inventory import (
    topology_for_targets as topology_for_targets,
)


def _sonic_router(net_env: Any, node: str) -> bool:
    identity = (getattr(net_env, "machine_identities", None) or {}).get(node)
    return identity is not None and "sonic" in getattr(identity, "capabilities", ())


def kernel_data_interface(net_env: Any, node: str, intf: str | None = None) -> str:
    """Kernel name of a topology data interface on ``node``.

    Names come from the environment inventory, never from the management
    network: Containerlab ``eth0`` is replaced by the node's first data port.
    SONiC routers map container ``eth{k}`` to ``Ethernet{4(k-1)}``. Kathara
    names pass through.
    """
    name = (
        first_data_interface(net_env, node)
        if not intf
        else resolve_default_intf(intf, net_env, node)
    )
    if not _sonic_router(net_env, node) or name.startswith("Ethernet"):
        return name
    from nika.net_env.utils.sonic.common import sonic_port

    try:
        return sonic_port(name)
    except ValueError:
        return name


def linked_routers(net_env, host: str) -> list[tuple[str, str, str]]:
    """Return local interface, peer router and peer interface using kernel names."""
    routers = set(getattr(net_env, "routers", None) or []) or {
        name
        for name, identity in (
            getattr(net_env, "machine_identities", None) or {}
        ).items()
        if identity.role == NodeRole.ROUTER
    }
    links = []
    for _key, tps in iter_link_termination_points(net_env):
        if len(tps) != 2:
            continue
        ends = [parse_endpoint(str(tp)) for tp in tps]
        for (node, intf), (peer, peer_intf) in (ends, ends[::-1]):
            if node == host and peer in routers and peer != host:
                links.append(
                    (
                        kernel_data_interface(net_env, node, intf),
                        peer,
                        kernel_data_interface(net_env, peer, peer_intf),
                    )
                )
    return links


def interface_on(net_env: Any, node: str, intf: str):
    return interface_resource(node, resolve_default_intf(intf, net_env, node))


def link_resource_from_tps(tps: tuple[str, ...]) -> FaultResource:
    return link_resource(canonical_link_name(tps))


def link_containing_endpoint(net_env: Any, node: str, intf: str) -> FaultResource:
    """Resolve the unique catalog link that contains ``node``/``intf``."""
    resolved = resolve_default_intf(intf, net_env, node)
    needle = f"{node}:{resolved}"
    matches = [
        link_resource_from_tps(tps) for tps in links_at_endpoint(net_env, needle)
    ]
    if not matches:
        raise UnresolvedRootCauseError(
            f"No link contains endpoint {needle!r} in scenario inventory."
        )
    if len(matches) > 1:
        ids = ", ".join(sorted(m.id for m in matches))
        raise UnresolvedRootCauseError(
            f"Endpoint {needle!r} matches multiple links: {ids}."
        )
    return matches[0]


def catalog_resources(
    net_env: Any,
    *,
    k8s_ingresses: Iterable[str] = (),
    k8s_services: list[dict] | None = None,
    k8s_network_policies: list[dict] | None = None,
) -> list[FaultResource]:
    """Closed catalog: every node, interface, and link, plus optional live k8s objects."""
    nodes: set[str] = set()
    # Preserve first-seen order, including shared segments and overlays.
    interfaces: dict[tuple[str, str], None] = {}
    links: dict[str, FaultResource] = {}

    lab = getattr(net_env, "lab", None)
    machines = getattr(lab, "machines", None) if lab is not None else None
    if isinstance(machines, dict):
        nodes.update(str(name) for name in machines)

    for _key, tps in iter_link_termination_points(net_env):
        for endpoint in tps:
            device, intf = parse_endpoint(endpoint)
            if device:
                nodes.add(device)
            if device and intf:
                interfaces[device, intf] = None
        link = link_resource_from_tps(tps)
        links.setdefault(link.id, link)

    overlay = getattr(net_env, "overlay_interfaces", None)
    attachments = overlay() if callable(overlay) else ()
    if not isinstance(attachments, Iterable):
        raise TypeError("overlay_interfaces() must yield device/interface pairs")
    for device, intf in attachments:
        nodes.add(device)
        interfaces[device, intf] = None

    items = [node_resource(name) for name in sorted(nodes)]
    items.extend(interface_resource(node, intf) for node, intf in interfaces)
    items.extend(links.values())
    for ref in k8s_ingresses:
        namespace, name = ref.split("/", 1)
        items.append(k8s_resource("Ingress", name, namespace=namespace))
    for kind, objects in (
        ("Service", k8s_services),
        ("NetworkPolicy", k8s_network_policies),
    ):
        for obj in objects or []:
            if name := str(obj.get("name") or ""):
                items.append(
                    k8s_resource(
                        kind, name, namespace=str(obj.get("namespace") or "") or None
                    )
                )
    return items
