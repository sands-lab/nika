"""Stateless probe-path resolution and echo helpers shared across link and path probes."""

from __future__ import annotations

import shlex
from dataclasses import replace
from typing import Any

from nika.failures.rca.inventory import (
    iter_link_termination_points,
    kernel_data_interface,
    parse_endpoint,
    resolve_default_intf,
)
from nika.failures.support.addressing import healthy_read, iface_ipv4
from nika.failures.support.oracle import is_ip_node
from nika.net_env.base import ProbePath
from nika.probes.exec import exec_or_empty
from nika.runtime.base import LabRuntime
from nika.runtime.spec import NodeRole
from nika.validation.symptom.probe import (
    echo as echo,
)
from nika.validation.symptom.probe import (
    is_endpoint_host,
    resolve_probe_path,
)


def is_end_host(failure: Any, node: str) -> bool:
    identity = failure.net_env.machine_identities.get(node)
    if identity is not None:
        # Infrastructure servers, such as a public web server or an RPKI
        # validator, are endpoints too: they terminate traffic, not forward it.
        return identity.role in {
            NodeRole.HOST,
            NodeRole.SERVICE,
            NodeRole.INFRASTRUCTURE,
        }
    return is_endpoint_host(node)


def topo_size(failure: Any) -> str:
    return getattr(failure.net_env, "topo_size", None) or "s"


def declared_probe(params: Any) -> bool:
    """Whether the fault names its own probe source."""
    return bool(
        getattr(params, "observer_device", None)
        or getattr(params, "symptom_host", None)
    )


def link_end_host(failure: Any, params: Any) -> str | None:
    """The end host on either side of the faulted link."""
    if is_end_host(failure, params.host_name):
        return params.host_name
    intf = resolve_default_intf(params.intf_name, failure.net_env, params.host_name)
    endpoint = f"{params.host_name}:{intf}"
    for _link, members in iter_link_termination_points(failure.net_env):
        if len(members) == 2 and endpoint in members:
            nodes = {parse_endpoint(str(member))[0] for member in members}
            (peer,) = nodes - {params.host_name} or {None}
            return peer if peer and is_end_host(failure, peer) else None
    return None


def link_probe_path(failure: Any, params: Any) -> ProbePath | None:
    """The scenario path, taken from the end host on the faulted link if it has one.

    Every path of an end host crosses its one data link, whichever side of the
    link the fault names. A probe source declared with the fault is kept.
    """
    path = resolve_probe_path(
        failure.scenario_name,
        params,
        topo_size=topo_size(failure),
        net_env=failure.net_env,
    )
    if path is None or declared_probe(params):
        return path
    host = link_end_host(failure, params)
    if host is None or host == path.dst_host:
        return path
    return replace(path, src_host=host)


def direct_peer_probe(failure: Any, params: Any) -> tuple[str, str] | None:
    """Return the outgoing interface and an on-link peer's IPv4 address."""
    env = failure.net_env
    host = params.host_name
    if not is_ip_node(env, host):
        return None
    intf = resolve_default_intf(params.intf_name, env, host)
    interface = kernel_data_interface(env, host, intf)
    # A bridge port has no address: replies go to the bridge, not to the port.
    if not iface_ipv4(failure.runtime, host, interface):
        return None
    endpoint = f"{host}:{intf}"
    for _link, members in iter_link_termination_points(env):
        if endpoint not in members:
            continue
        for member in members:
            peer, port = parse_endpoint(member)
            if peer == host or not port:
                continue
            addr = iface_ipv4(
                failure.runtime, peer, kernel_data_interface(env, peer, port)
            )
            if addr:
                route = exec_or_empty(
                    failure.runtime,
                    host,
                    f"ip -4 route get {addr} oif {shlex.quote(interface)}",
                )
                if route.split()[:3] == [addr, "dev", interface]:
                    return interface, addr
    return None


def link_ipv4(failure: Any, node: str, intf: str) -> str:
    """Data-plane IPv4 on ``node``'s topology interface ``intf``."""
    return iface_ipv4(
        failure.runtime, node, kernel_data_interface(failure.net_env, node, intf)
    )


def clean_echo(
    runtime: LabRuntime, src: str, dst: str, *, interface: str | None = None
) -> dict[str, Any]:
    """Echoes to a destination that should answer every one (see ``healthy_read``)."""
    read, reads = healthy_read(
        lambda: echo(runtime, src, dst, interface=interface),
        lambda r: r["loss_percent"],
    )
    return {**read, "reads": reads}
