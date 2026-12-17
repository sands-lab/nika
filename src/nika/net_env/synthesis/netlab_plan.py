"""Compile routing plans through netlab's topology transformation and templates.

NetComplete chooses parameters; netlab renders device syntax. Neither tool
supplies the behavior predicates used to accept the resulting configuration.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from ipaddress import IPv4Network
from pathlib import Path

import yaml

from nika.net_env.routing.bgp.frr import customer_export_route_map
from nika.net_env.routing.bgp.plan import BgpNodePlan, BgpPlan
from nika.net_env.routing.bgp.policy import business_prefixes
from nika.net_env.routing.igp.frr import ISIS_PROCESS, isis_net_from_router_id
from nika.net_env.routing.igp.ifaces import srl_ethernet_name
from nika.net_env.routing.igp.plan import PlannedNode, RoutingPlan
from nika.net_env.synthesis.netlab import run_netlab
from nika.net_env.synthesis.netlab_security import has_security_policy
from nika.net_env.utils.nokia_srlinux.common import SRL_IMAGE, SRL_TYPE
from nika.utils.yaml_io import load_yaml


def analysis_device(device_profile: str, igp: str = "ospf") -> str:
    """Return the syntax Batfish analyzes for a deployment's routers.

    Batfish parses FRR and IOS XR but models IS-IS only for IOS XR. Other
    deployments are analyzed through their design rendered by netlab: FRR for
    OSPF, IOS XR for IS-IS.
    """
    return "iosxr" if device_profile == "iosxr" or igp == "isis" else "frr"


def netlab_topology(
    plan: RoutingPlan,
    bgp: BgpPlan | None,
    device_profile: str,
    *,
    render_device: str | None = None,
) -> dict:
    """Translate explicit addresses, directed costs, ASes and policies to netlab.

    Scope is capability based: IPv4 OSPF or L2 IS-IS with ordinary BGP,
    plus the existing FRR OSPF/eBGP security overlays. ``device_profile``
    selects the design; ``render_device`` (default: the same profile) selects
    the configuration syntax netlab emits for it.
    """
    device_profile = str(device_profile)
    render = str(render_device or device_profile)
    _validate_profile(plan, bgp, device_profile, render)
    bgp_nodes = {n.device_name: n for n in bgp.nodes} if bgp else {}
    if bgp and set(bgp_nodes) != {n.device_name for n in plan.nodes}:
        raise ValueError("BGP and IGP plans must contain the same nodes")
    topology = _topology_defaults(plan, bgp, device_profile, render)
    business = business_prefixes(o.prefix for o in bgp.originated) if bgp else []
    if bgp and device_profile == "nokia_srlinux":
        from nika.net_env.routing.bgp.srl import SRL_BUSINESS_PREFIXES

        business = list(SRL_BUSINESS_PREFIXES)
    for node in plan.nodes:
        data = _igp_node(node, plan.igp, render)
        if bgp:
            bnode = bgp_nodes[node.device_name]
            data.update(
                {
                    "bgp.as": bnode.asn,
                    "bgp.router_id": bnode.router_id,
                }
            )
            if "rr" in bnode.roles:
                data["bgp.rr"] = True
            if bnode.cluster_id:
                data["bgp.rr_cluster_id"] = bnode.cluster_id
            routing = _routing_policy(bgp, bnode, business)
            if render != "routeros":
                data["routing"] = routing
        topology["nodes"][node.device_name] = data
    topology["links"] = _topology_links(plan, bgp, bgp_nodes, render)
    return topology


def _validate_profile(
    plan: RoutingPlan, bgp: BgpPlan | None, device_profile: str, render: str
) -> None:
    supported = {"frr", "iosxr", "nokia_srlinux", "routeros"}
    if device_profile not in supported or render not in supported:
        raise ValueError(
            "netlab construction currently supports FRR, IOS XR, Nokia SR Linux and RouterOS"
        )
    if plan.igp == "isis" and render == "routeros":
        # netlab's routeros7 device declares no IS-IS feature.
        raise ValueError("netlab has no RouterOS IS-IS configuration module")
    if plan.igp not in {"ospf", "isis"} or (
        plan.igp == "isis" and render not in {"frr", "iosxr", "nokia_srlinux"}
    ):
        raise ValueError("netlab plan construction requires OSPF or supported L2 IS-IS")
    if bgp and bgp.mode not in {"ibgp_rr", "ebgp"}:
        raise ValueError("netlab plan construction requires a supported BGP mode")
    if bgp is None:
        return
    security = any(
        bgp.inventory.get(k) for k in ("rpki", "rtbh", "leak_prefixes")
    ) or any(has_security_policy(n) for n in bgp.nodes)
    if security and (
        device_profile != "frr"
        or plan.igp != "ospf"
        or bgp.mode != "ebgp"
        or bool(bgp.inventory.get("rpki")) == bool(bgp.inventory.get("rtbh"))
    ):
        raise ValueError(
            "netlab security overlays require FRR OSPF/eBGP and one security profile"
        )


def _topology_defaults(
    plan: RoutingPlan, bgp: BgpPlan | None, device_profile: str, render: str
) -> dict:
    netlab_device = str(
        {
            "nokia_srlinux": "srlinux",
            "routeros": "routeros7",
        }.get(render, render)
    )
    topology: dict = {
        "name": "nika",
        "provider": "clab",  # Transformation only: NIKA still owns deployment.
        "defaults.device": netlab_device,
        "defaults.sources.list": ["package:topology-defaults.yml"],
        "defaults.const.MAX_NODE_ID": max(150, len(plan.nodes) + 1),
        "defaults.const.MAX_NODE_ID_LENGTH": 63,
        "addressing.mgmt.ipv4": "172.31.0.0/16",
        "module": [plan.igp],
        plan.igp: {"process": 1, "area": "0.0.0.0"}
        if plan.igp == "ospf"
        else {
            "instance": "default" if render == "nokia_srlinux" else ISIS_PROCESS,
            "type": "level-2",
            "af": {"ipv4": True},
        },
        "nodes": {},
        "links": [],
    }
    if render == "frr":
        # NIKA owns Linux interface and management setup, and its FRR routers
        # run FRR's default (traditional) profile.
        topology["defaults.devices.frr.clab.group_vars.netlab_mgmt_vrf"] = False
        topology["defaults.devices.frr.clab.group_vars.netlab_frr_defaults"] = (
            "traditional"
        )
    if render == "frr" and plan.igp == "isis":
        topology["defaults.devices.frr.features.isis.loopback.passive"] = True
    if render == "iosxr":
        # The routing plan announces router loopbacks as passive IGP interfaces,
        # as NIKA's native XR renderer does; upstream XR templates do not.
        topology[f"defaults.devices.iosxr.features.{plan.igp}.loopback.passive"] = True
    if bgp:
        topology.update(
            {
                "module": [plan.igp, "bgp"]
                if render == "routeros"
                else [plan.igp, "bgp", "routing"],
                "bgp": {
                    "advertise_loopback": False,
                    "advertise_roles": [],
                    # Preserve reflected next hops (RFC 4456). NIKA's FRR eBGP
                    # design sets next-hop-self on intra-AS sessions instead.
                    "next_hop_self": device_profile == "frr" and bgp.mode == "ebgp",
                },
            }
        )
        if render != "routeros":
            topology["plugin"] = ["bgp.policy"]
    return topology


def _igp_node(node: PlannedNode, igp: str, render: str) -> dict:
    data: dict[str, object] = {"loopback": {"ipv4": f"{node.loopback}/32"}}
    if render == "nokia_srlinux":
        data.update({"box": SRL_IMAGE, "clab.type": SRL_TYPE})
    elif render == "routeros":
        from nika.net_env.utils.routeros.common import IMAGE

        data.update({"box": IMAGE, "clab.type": "vr-ros"})
    if igp == "ospf":
        data["ospf.router_id"] = node.router_id
    else:
        data["isis.net"] = isis_net_from_router_id(node.router_id)
    return data


def _routing_policy(bgp: BgpPlan, bnode: BgpNodePlan, business: Sequence[str]) -> dict:
    prefixes = {"BUSINESS": [{"ipv4": p} for p in business]}
    policies = {
        name: [{"action": "permit", "match": {"prefix": "BUSINESS"}}]
        for name in ("BGP-IN", "BGP-OUT")
    }
    if site := bgp.customer_site:
        # Every router admits the customer prefix; only the provider
        # exports it, on its session to the partner AS.
        prefixes["CUSTOMERS"] = [{"ipv4": site.prefix}]
        customer = {"action": "permit", "match": {"prefix": "CUSTOMERS"}}
        policies["BGP-IN"].append(customer)
        if bnode.device_name == site.provider:
            policies[customer_export_route_map(site.partner_asn)] = [
                policies["BGP-OUT"][0],
                customer,
            ]
    imports = dict(bnode.import_policies)
    for i, session in enumerate(bnode.sessions):
        if session.remote_ip not in imports:
            continue
        if session.session_type != "ebgp":
            raise ValueError("netlab import policies require an external peer")
        entries = []
        for j, term in enumerate(imports[session.remote_ip]):
            name = f"NC_PFX_{i}_{j}"
            prefixes[name] = [{"ipv4": term.prefix}]
            entry = {
                "action": "permit"
                if term.permit and term.prefix in business
                else "deny",
                "match": {"prefix": name},
            }
            if entry["action"] == "permit" and term.local_preference is not None:
                entry["set"] = {"locpref": term.local_preference}
            entries.append(entry)
        policies[f"NC_IN_{i}"] = entries + policies["BGP-IN"]
    return {"prefix": prefixes, "policy": policies}


def _topology_links(
    plan: RoutingPlan,
    bgp: BgpPlan | None,
    bgp_nodes: dict[str, BgpNodePlan],
    render: str,
) -> list[dict]:
    from nika.net_env.utils.iosxr.common import iosxr_interface
    from nika.net_env.utils.routeros.common import routeros_interface

    native = {
        "iosxr": iosxr_interface,
        "nokia_srlinux": srl_ethernet_name,
        "routeros": routeros_interface,
    }.get(render, lambda name: name)
    links: list[dict] = []
    by_interface = {
        (n.device_name, i.name): i for n in plan.nodes for i in n.interfaces
    }

    def endpoint(device: str, interface: str) -> dict:
        iface = by_interface[device, interface]
        maximum = 65534 if plan.igp == "ospf" else 16777214
        if not 1 <= iface.metric <= maximum:
            raise ValueError(f"netlab {plan.igp} costs must be in 1..{maximum}")
        result = {
            "node": device,
            "ifname": native(interface),
            "ipv4": f"{iface.address}/{iface.prefixlen}",
            plan.igp: {"cost": iface.metric, "passive": iface.passive},
        }
        if plan.igp == "isis":
            result["isis"]["type"] = "level-2"
        if bgp:
            result["bgp.advertise"] = False
            bnode = bgp_nodes[device]
            peer = next(
                (s for s in bnode.sessions if s.remote_ip == iface.peer_address), None
            )
            if peer and peer.session_type == "ebgp" and render != "routeros":
                index = bnode.sessions.index(peer)
                policy = (
                    f"NC_IN_{index}"
                    if peer.remote_ip in dict(bnode.import_policies)
                    else "BGP-IN"
                )
                site = bgp.customer_site
                result["bgp.policy"] = {
                    "in": policy,
                    "out": customer_export_route_map(site.partner_asn)
                    if site
                    and device == site.provider
                    and peer.remote_ip == site.partner_ip
                    else "BGP-OUT",
                }
        return result

    backbone = set()
    for link in plan.links:
        backbone.update(
            ((link.endpoint_a, link.iface_a), (link.endpoint_b, link.iface_b))
        )
        links.append(
            {
                "type": "p2p",
                # Keep external subnet reachability inside each AS, without peers.
                "role": "passive"
                if by_interface[link.endpoint_a, link.iface_a].passive
                else "internal",
                "interfaces": [
                    endpoint(link.endpoint_a, link.iface_a),
                    endpoint(link.endpoint_b, link.iface_b),
                ],
            }
        )
    if bgp and (site := bgp.customer_site):
        (provider,) = [n for n in plan.nodes if n.device_name == site.provider]
        interface = bgp.customer_interface(provider)
        if interface is None:
            raise ValueError("Missing customer provider interface")
        links.append(
            {
                "type": "stub",
                plan.igp: False,
                "interfaces": [
                    {
                        "node": site.provider,
                        # The lab attaches the customer after the plan's interfaces.
                        "ifname": native(interface),
                        "ipv4": f"{site.gateway}/{IPv4Network(site.prefix).prefixlen}",
                        "bgp.advertise": True,
                    }
                ],
            }
        )
    loopback = {
        "iosxr": "Loopback{}",
        "nokia_srlinux": "lo0.{}",
        "routeros": "lo1",
    }.get(render, "lo{}")
    for node in plan.nodes:
        for iface in node.interfaces:
            if (node.device_name, iface.name) not in backbone:
                links.append(
                    {
                        "type": "stub",
                        "interfaces": [endpoint(node.device_name, iface.name)],
                    }
                )
        if bgp:
            for index, origin in enumerate(bgp_nodes[node.device_name].originated, 1):
                links.append(
                    {
                        "type": "loopback",
                        plan.igp: False,
                        "bgp.advertise": True,
                        "interfaces": [
                            {
                                "node": node.device_name,
                                "ifname": loopback.format(index),
                                "ipv4": f"{origin.ping_address}/{IPv4Network(origin.prefix).prefixlen}",
                            }
                        ],
                    }
                )
    return links


def generate_netlab_configs(
    plan: RoutingPlan,
    bgp: BgpPlan | None,
    device_profile: str,
    directory: Path,
    *,
    render_device: str | None = None,
    changes=(),
) -> dict[str, str]:
    """Run pinned upstream compilation offline and retain input/model/fragments.

    The caller owns the directory: netlab replaces its node_files subdirectory.
    No provider deployment or shell configuration fragment is executed.
    ``render_device`` emits the ``device_profile`` design in another syntax;
    ``changes`` are design changes rendered into the configurations.
    """
    device_profile = str(device_profile)
    render = str(render_device or device_profile)
    topology = netlab_topology(plan, bgp, device_profile, render_device=render)
    configs, transformed = run_netlab(topology, directory, changes)
    # Completing statements follow the model the templates rendered, which
    # includes the design changes of a negative control.
    rendered_model = configs.model
    if bgp and render != "routeros":
        configs = _bind_ibgp_policies(
            configs, rendered_model, bgp.mode, customer=bool(bgp.customer_site)
        )
    if render == "frr" and bgp:
        # netlab requires unique virtual interface identities. NIKA already owns
        # one dummy interface with multiple origin addresses; bind those emitted
        # address blocks back to that same fixed Linux interface.
        for node in bgp.nodes:
            for index in range(2, len(node.originated) + 1):
                configs[node.device_name] = re.sub(
                    rf"^interface lo{index}$",
                    "interface lo1",
                    configs[node.device_name],
                    flags=re.M,
                )
        from nika.net_env.synthesis.netlab_security import apply_netlab_security_overlay

        # The overlay checks the unchanged design against the plan and binds
        # its statements by peer address, which design changes keep.
        configs = apply_netlab_security_overlay(configs, transformed, bgp)
        # Existing incident injectors address these fixed admission policies.
        # Bind the upstream AF-qualified names consistently at definitions and
        # references; the generated prefix tests and actions remain unchanged.
        for name, text in configs.items():
            configs[name] = re.sub(
                r"(?<!\S)(BUSINESS|CUSTOMERS|BGP-IN|BGP-OUT(?:-AS[0-9]+)?)-ipv4(?!\S)",
                r"\1",
                text,
            )
    if render == "routeros":
        configs = _routeros_policy_fragments(configs, rendered_model, bgp)
    # Netlab derives sessions from explicit AS/RR inputs. Reject a different sketch
    # rather than silently changing the authored control-plane design.
    actual, expected = set(), set()
    if bgp:
        expected = {
            (s.local_device, s.remote_ip, s.remote_asn, s.route_reflector_client)
            for s in bgp.sessions
        }
        actual = {
            (name, s["ipv4"], s["as"], bool(s.get("rr_client")))
            for name, n in transformed["nodes"].items()
            for s in n["bgp"]["neighbors"]
        }
    if actual != expected:
        raise ValueError("netlab-derived BGP sessions differ from the fixed sketch")
    if bgp:
        # Node origins also include profile prefixes outside the business set,
        # such as the RPKI profile's leak prefixes.
        origins = {(n.device_name, o.prefix) for n in bgp.nodes for o in n.originated}
        if site := bgp.customer_site:
            origins.add((site.provider, site.prefix))
        advertised = {
            (name, prefix["ipv4"])
            for name, node in transformed["nodes"].items()
            for prefix in node["bgp"].get("advertise", [])
        }
        if advertised != origins:
            raise ValueError(
                "netlab-derived prefix origins differ from the fixed sketch"
            )
    return configs


def generate_plan_configs(env, directory: Path, changes=()) -> dict[str, str]:
    """Generate a planned deployment's router configurations with netlab."""
    generated = generate_netlab_configs(
        env.plan, env.bgp_plan, env.device_profile, directory, changes=changes
    )
    if env.backend == "containerlab":
        from nika.net_env.synthesis.netlab_srl import retain_srl_attributes

        generated = retain_srl_attributes(generated, env.native_routing_documents())
    return generated


def _routeros_policy_fragments(configs, transformed, bgp):
    """Complete RouterOS areas netlab 26.10 does not generate (origins/policy)."""
    if bgp is None:
        return configs
    from nika.net_env.utils.routeros.render import filter_rule

    bgp_nodes = {node.device_name: node for node in bgp.nodes}
    result = dict(configs)
    business = business_prefixes(o.prefix for o in bgp.originated)
    for name, node in transformed["nodes"].items():
        bnode = bgp_nodes[name]
        lines = ["# Policy bindings and business origins"]
        origins = sorted({o.prefix for o in bnode.originated})
        current = configs[name]
        if origins and "name=lo1 protocol-mode=none" not in current:
            lines.append("/interface/bridge add name=lo1 protocol-mode=none")
            for origin in sorted(bnode.originated, key=lambda item: item.prefix):
                plen = IPv4Network(origin.prefix).prefixlen
                if f"address={origin.ping_address}/{plen}" not in current:
                    lines.append(
                        f"/ip/address add interface=lo1 address={origin.ping_address}/{plen}"
                    )
        # A negative control may withdraw an origin from the rendered model.
        advertised = {
            str(prefix.get("ipv4"))
            for prefix in node.get("bgp", {}).get("advertise", [])
        }
        for origin in sorted(bnode.originated, key=lambda item: item.prefix):
            if (
                origin.prefix in advertised
                and f"list=bgp-networks address={origin.prefix}" not in current
            ):
                lines.append(
                    f"/ip/firewall/address-list add list=bgp-networks address={origin.prefix}"
                )
        for prefix in business:
            lines.append(
                filter_rule("POLICY-BGP-IN", f"if (dst == {prefix}) {{ accept; }}")
            )
            lines.append(
                filter_rule("POLICY-BGP-OUT", f"if (dst == {prefix}) {{ accept; }}")
            )
        site = bgp.customer_site
        customer = f"if (dst == {site.prefix}) {{ accept; }}" if site else None
        if customer:
            lines.append(filter_rule("POLICY-BGP-IN", customer))
        for chain in ("POLICY-BGP-IN", "POLICY-BGP-OUT"):
            lines.append(filter_rule(chain, "reject;"))
        if customer and site and name == site.provider:
            lines.append(filter_rule("POLICY-CUSTOMER-OUT", customer))
            lines.append(filter_rule("POLICY-CUSTOMER-OUT", "jump POLICY-BGP-OUT;"))
        exports = {
            session.remote_ip: f"POLICY-{chain}"
            for session, _, chain in bnode.session_policies(
                site, default_import="BGP-IN"
            )
        }
        imports = dict(bnode.import_policies)
        for index, session in enumerate(
            sorted(bnode.sessions, key=lambda s: (s.remote_ip, s.remote_device))
        ):
            chain = f"POLICY-NC-IN-{index}"
            if session.remote_ip in imports:
                for term in imports[session.remote_ip]:
                    action = "jump POLICY-BGP-IN;" if term.permit else "reject;"
                    if term.permit and term.local_preference is not None:
                        action = f"set bgp-local-pref {term.local_preference}; {action}"
                    lines.append(
                        filter_rule(chain, f"if (dst == {term.prefix}) {{ {action} }}")
                    )
                lines.append(filter_rule(chain, "jump POLICY-BGP-IN;"))
            else:
                chain = "POLICY-BGP-IN"
            peer = session.remote_ip.replace(".", "_")
            lines.append(
                f"/routing/bgp/connection set [/routing/bgp/connection find name={peer}] "
                f"input.filter={chain} output.filter-chain={exports[session.remote_ip]} local.address={session.local_ip}"
            )
        result[name] += "\n" + "\n".join(lines) + "\n"
    return result


def _bind_ibgp_policies(configs, transformed, mode, *, customer=False):
    """Attach upstream-generated admission policies to actual iBGP neighbors.

    netlab 26.10 bgp.policy binds external peers only. NIKA's fixed sketch applies
    the same admission policy within an AS. Keep that binding while letting the
    upstream routing module generate the prefix tests and policy actions.
    NIKA's FRR eBGP design imports with BGP-IN on iBGP but exports without
    BGP-OUT, so border routers receive leak prefixes inside their AS.
    """
    result = dict(configs)
    for name, node in transformed["nodes"].items():
        peers = [
            p["ipv4"]
            for p in node.get("bgp", {}).get("neighbors", [])
            if p["type"] == "ibgp"
        ]
        if not peers:
            continue
        if node["device"] == "srlinux":
            document = load_yaml(result[name])
            for peer in peers:
                base = f"/network-instance[name=default]/protocols/bgp/neighbor[peer-address={peer}]/afi-safi[afi-safi-name=ipv4-unicast]"
                for direction, policies in (
                    ("import", ["BGP-IN"]),
                    ("export", ["default_bgp_export", "BGP-OUT"]),
                ):
                    document["operations"].append(
                        {
                            "operation": "replace",
                            "path": base + f"/{direction}-policy",
                            "value": policies,
                        }
                    )
            result[name] = yaml.safe_dump(document, sort_keys=False)
            continue
        asn = node["bgp"]["as"]
        lines = [f"router bgp {asn}"]
        if node["device"] == "frr":
            bindings = (("BGP-IN-ipv4", "in"),)
            if mode != "ebgp":
                bindings += (("BGP-OUT-ipv4", "out"),)
            for policy, _ in bindings:
                if not re.search(rf"^route-map {policy} ", result[name], re.M):
                    raise ValueError("Missing upstream iBGP admission policy")
            lines.append(" address-family ipv4 unicast")
            for peer in peers:
                lines.extend(
                    f"  neighbor {peer} route-map {policy} {direction}"
                    for policy, direction in bindings
                )
            lines.append(" exit-address-family")
        elif node["device"] == "iosxr":
            for policy in ("BGP-IN", "BGP-OUT"):
                if not re.search(rf"^route-policy {policy}$", result[name], re.M):
                    raise ValueError("Missing upstream iBGP admission policy")
            for peer in peers:
                lines.extend(
                    [
                        f" neighbor {peer}",
                        "  address-family ipv4 unicast",
                        "   route-policy BGP-IN in",
                        "   route-policy BGP-IN out"
                        if customer
                        else "   route-policy BGP-OUT out",
                        "  !",
                        " !",
                    ]
                )
        else:
            raise ValueError("Unsupported iBGP policy-binding device")
        result[name] += "\n" + "\n".join(lines) + "\n!\n"
    for name, node in transformed["nodes"].items():
        if node["device"] == "iosxr" and any(
            neighbor["type"] == "ebgp"
            for neighbor in node.get("bgp", {}).get("neighbors", ())
        ):
            # Require explicit policies on external sessions after netlab's
            # initially permissive global BGP setting.
            result[name] += (
                f"\nrouter bgp {node['bgp']['as']}\n no bgp unsafe-ebgp-policy\n!\n"
            )
    return result
