"""Expose the fixed Enterprise overlay bindings to configuration generators."""

import re

from nika.net_env.enterprise_branch.lab import EnterpriseBranch
from nika.net_env.enterprise_branch.routeros import OVERLAY_VRF
from nika.net_env.utils.routeros.common import routeros_port


def private_key_token(node):
    return f"RQ1_WG_PRIVATE_{node}"


def public_key_token(node):
    return f"RQ1_WG_PUBLIC_{node}"


def fixed_overlay(env):
    if not isinstance(env, EnterpriseBranch):
        return None
    overlay = {}
    native = getattr(env, "native_routers", {})
    for site, edge in sorted(env._edges.items()):
        native_edge = native.get(edge.name) == "routeros"
        ports = {
            vrf: routeros_port(env, edge.name, port) if native_edge else port
            for command in edge.cmd_list
            if (
                match := re.fullmatch(
                    r"ip link set dev (eth\d+) master (vrf_\w+)", command
                )
            )
            for port, vrf in [match.groups()]
        }
        lans = [
            {
                "prefix": lan.prefix,
                "interface": ports[lan.vrf],
                "vrf": lan.vrf,
                "advertise_in_overlay": lan.advertise,
            }
            for lan in env.spec.sites[site].lans
        ]
        tunnels = []
        for tunnel in env.built_tunnels:
            if site == tunnel.spoke:
                interface, peer = tunnel.spoke_iface, tunnel.hub
                peer_port = tunnel.listen_port_hub
            elif site == tunnel.hub:
                interface, peer = tunnel.hub_iface, tunnel.spoke
                peer_port = tunnel.listen_port_spoke
            else:
                continue
            address, peer_address, port, _, _, _, peer_wan = edge.tunnels[interface]
            peer_node = env._edges[peer].name
            binding = {
                "interface": interface,
                "address": address,
                "peer_node": peer_node,
                "peer_address": peer_address,
                "peer_asn": env.spec.sites[peer].asn,
                "wan_interface": edge.wan[tunnel.provider][3],
                "wan_gateway": edge.wan[tunnel.provider][1],
                "peer_wan_address": peer_wan,
                "listen_port": port,
                "peer_listen_port": peer_port,
            }
            if native_edge:
                binding["wan_interface"] = routeros_port(
                    env, edge.name, binding["wan_interface"]
                )
                binding["peer_public_key_token"] = public_key_token(peer_node)
            tunnels.append(binding)
        overlay[edge.name] = {
            "asn": env.spec.sites[site].asn,
            "tunnel_vrf": OVERLAY_VRF if native_edge else "default",
            "tunnels": tunnels,
            "lans": lans,
        }
        if native_edge:
            overlay[edge.name]["private_key_token"] = private_key_token(edge.name)
    return overlay


def key_bindings(env):
    if not isinstance(env, EnterpriseBranch) or not any(
        profile == "routeros" for profile in getattr(env, "native_routers", {}).values()
    ):
        return {}
    bindings = {}
    for edge in env._edges.values():
        private, public = env._key_pairs[edge.key_idx]
        bindings[private_key_token(edge.name)] = private
        bindings[public_key_token(edge.name)] = public
    return bindings


def substitute(text, bindings):
    for source, target in bindings.items():
        text = text.replace(source, target)
    return text
