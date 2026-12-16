"""Compile fixed SR Linux BGP sketches with netlab's upstream policy module."""

from __future__ import annotations

import re
from collections import defaultdict
from ipaddress import IPv4Address, IPv4Interface, IPv4Network, IPv6Interface
from pathlib import Path

import yaml

from nika.net_env.synthesis.netlab import export_rules, run_netlab
from nika.net_env.synthesis.parameters import RoutingParameters
from nika.net_env.synthesis.srl_updates import srl_config_document
from nika.net_env.utils.nokia_srlinux.common import SRL_IMAGE, SRL_TYPE
from nika.utils.yaml_io import load_yaml


def _ospf_interfaces(document, node):
    """Bind the committed SR Linux OSPFv2 instance to its routed interfaces."""
    (instance,) = document["srl_nokia-network-instance:network-instance"]
    processes = instance["protocols"].get("srl_nokia-ospf:ospf", {}).get("instance", ())
    enabled = [p for p in processes if p["admin-state"] == "enable"]
    if not enabled:
        return {}
    (process,) = enabled
    if process["version"] != "ospf-v2" or set(process) - {
        "name",
        "admin-state",
        "version",
        "router-id",
        "area",
    }:
        raise ValueError("Unsupported SR Linux OSPF instance in FRR projection")
    node["module"].append("ospf")
    node["ospf.router_id"] = str(IPv4Address(process["router-id"]))
    attachments = {}
    for area in process["area"]:
        if set(area) != {"area-id", "interface"}:
            raise ValueError("Unsupported SR Linux OSPF area attributes")
        for port in area["interface"]:
            name = port["interface-name"]
            if (
                not name.endswith(".0")
                or name in attachments
                or set(port) - {"interface-name", "interface-type", "passive", "metric"}
            ):
                raise ValueError(f"Unsupported SR Linux OSPF interface: {name}")
            attrs = {
                "area": str(IPv4Address(area["area-id"])),
                "passive": port.get("passive", False),
            }
            if "interface-type" in port:
                attrs["network_type"] = port["interface-type"]
            if "metric" in port:
                attrs["cost"] = port["metric"]
            if name == "system0.0":
                if set(port) != {"interface-name"}:
                    raise ValueError("Unsupported SR Linux OSPF loopback attributes")
                attrs = {"area": attrs["area"]}
            attachments[name] = attrs
    node["loopback"]["ospf"] = attachments.pop("system0.0", False)
    return attachments


_Port = tuple[str, str]
_Peers = dict[str, list[tuple[str, int]]]


def _srl_node(name: str, document: dict) -> tuple[dict, dict]:
    try:
        (instance,) = document["srl_nokia-network-instance:network-instance"]
        (_, bgp) = next(
            (key, value)
            for key, value in instance["protocols"].items()
            if key.endswith("-bgp:bgp")
        )
        asn = int(bgp["autonomous-system"])
        router_id = str(IPv4Address(bgp["router-id"]))
        (system0,) = [
            row
            for row in document["srl_nokia-interfaces:interface"]
            if row["name"] == "system0"
        ]
        (loopback,) = system0["subinterface"]
        (loopback_address,) = loopback["ipv4"]["address"]
        loopback_ipv4 = str(IPv4Interface(loopback_address["ip-prefix"]))
        loopback_ipv6 = loopback.get("ipv6", {}).get("address", [])
        if len(loopback_ipv6) > 1:
            raise ValueError("SR Linux system0 supports one IPv6 address")
        if IPv4Interface(loopback_ipv4).ip != IPv4Address(router_id):
            raise ValueError("SR Linux BGP router ID must match system0 IPv4")
    except (KeyError, StopIteration, ValueError) as exc:
        raise ValueError(f"Unsupported SR Linux BGP sketch on {name!r}") from exc

    loopback_data = {"ipv4": loopback_ipv4}
    if loopback_ipv6:
        loopback_data["ipv6"] = str(IPv6Interface(loopback_ipv6[0]["ip-prefix"]))
    node = {
        "box": SRL_IMAGE,
        "clab.type": SRL_TYPE,
        "loopback": loopback_data,
        "module": ["bgp", "routing"],
        "bgp.as": asn,
        "bgp.router_id": router_id,
    }
    return node, bgp


def _srl_ports(name: str, document: dict, ports: dict[_Port, dict]) -> None:
    for row in document["srl_nokia-interfaces:interface"]:
        if row["name"] == "system0":
            continue
        (subinterface,) = row.get("subinterface", [])
        addresses = subinterface.get("ipv4", {}).get("address", [])
        if len(addresses) != 1:
            raise ValueError(
                f"SR Linux netlab requires one IPv4 address per routed interface: {name}:{row['name']}"
            )
        address = str(IPv4Interface(addresses[0]["ip-prefix"]))
        if (name, row["name"]) in ports:
            raise ValueError(f"Duplicate SR Linux interface: {name}:{row['name']}")
        endpoint = {
            "node": name,
            "ifname": row["name"],
            "ipv4": address,
            "bgp.advertise": False,
        }
        ports[name, row["name"]] = endpoint
        ipv6_addresses = subinterface.get("ipv6", {}).get("address", [])
        if len(ipv6_addresses) > 1:
            raise ValueError(
                f"SR Linux netlab requires one IPv6 address per interface: {name}:{row['name']}"
            )
        if ipv6_addresses:
            endpoint["ipv6"] = str(IPv6Interface(ipv6_addresses[0]["ip-prefix"]))


def _peer_links(
    nodes: dict[str, dict],
    ports: dict[_Port, dict],
    peer_rows: _Peers,
    env,
) -> tuple[list[dict], dict[tuple[str, str, int], dict]]:
    """Resolve addressed peers once and retain the endpoint for policy binding."""
    addresses = {key: IPv4Interface(port["ipv4"]) for key, port in ports.items()}
    by_ip = defaultdict(list)
    by_network = defaultdict(list)
    for key, address in addresses.items():
        by_ip[address.ip].append(key)
        by_network[key[0], address.network].append(key)
    links = []
    endpoints = {}
    used = set()
    for name, peers in peer_rows.items():
        for peer, remote_asn in peers:
            matches = [key for key in by_ip[IPv4Address(peer)] if key[0] != name]
            if len(matches) != 1:
                raise ValueError(f"SR Linux peer {name}:{peer} has no unique interface")
            remote = matches[0]
            remote_name = remote[0]
            if nodes[remote_name]["bgp.as"] != remote_asn:
                raise ValueError(f"SR Linux peer AS mismatch for {name}:{peer}")
            candidates = by_network[name, addresses[remote].network]
            if len(candidates) != 1:
                raise ValueError(
                    f"SR Linux peer {name}:{peer} has no unique local interface"
                )
            local = candidates[0]
            if (str(addresses[local].ip), nodes[name]["bgp.as"]) not in peer_rows[
                remote_name
            ]:
                raise ValueError(f"SR Linux peer {name}:{peer} is not reciprocal")
            if (name, peer, remote_asn) not in endpoints:
                left, right = ports[local].copy(), ports[remote].copy()
                endpoints[name, peer, remote_asn] = left
                endpoints[
                    remote_name, str(addresses[local].ip), nodes[name]["bgp.as"]
                ] = right
                links.append({"type": "p2p", "interfaces": [left, right]})
                used.update((local, remote))
    origins = env.bgp_origin_prefixes()
    if not origins:
        raise ValueError("SR Linux BGP sketch has no declared origin prefixes")
    for prefix, owner in origins.items():
        network = IPv4Network(prefix, strict=False)
        if owner not in nodes:
            raise ValueError(f"Unknown SR Linux origin node: {owner}")
        if len(by_network[owner, network]) != 1:
            raise ValueError(
                f"Origin {prefix} does not match one fixed interface on {owner}"
            )
        nodes[owner].setdefault("bgp.advertise", []).append({"ipv4": str(network)})
    links.extend(
        {"type": "stub", "interfaces": [port]}
        for key, port in ports.items()
        if key not in used
    )
    return links, endpoints


def _bind_exports(
    nodes: dict[str, dict],
    endpoints: dict[tuple[str, str, int], dict],
    solved: RoutingParameters,
) -> None:
    ports = {(node, peer): port for (node, peer, _), port in endpoints.items()}
    export_map = {(item.node, item.neighbor): item.terms for item in solved.bgp_exports}
    if export_map and set(export_map) != ports.keys():
        raise ValueError("Solved SR Linux exports must cover every fixed BGP peer")
    for index, ((node_name, neighbor), terms) in enumerate(sorted(export_map.items())):
        routing = nodes[node_name].setdefault("routing", {"prefix": {}, "policy": {}})
        statements = export_rules(routing["prefix"], terms, f"NC_PFX_{index}_", start=1)
        statements.append({"action": "deny"})
        policy = f"NC_OUT_{index}"
        routing["policy"][policy] = statements
        ports[node_name, neighbor]["bgp.policy"] = {"out": policy}


def _project_frr(topology: dict, documents: dict[str, dict]) -> None:
    nodes, links = topology["nodes"], topology["links"]
    ospf = {
        name: _ospf_interfaces(document, nodes[name])
        for name, document in documents.items()
    }
    topology["defaults.device"] = "frr"
    for node in nodes.values():
        node.pop("box")
        node.pop("clab.type")
        node["loopback"].pop("ipv6", None)
    for link in links:
        for endpoint in link["interfaces"]:
            node = endpoint["node"]
            if "ospf" in nodes[node]["module"]:
                endpoint["ospf"] = ospf[node].pop(endpoint["ifname"] + ".0", False)
                link["role"] = "internal"
            endpoint["ifname"] = frr_interface(endpoint["ifname"])
            endpoint.pop("ipv6", None)
    if any(ospf.values()):
        raise ValueError("OSPF refers to an unknown SR Linux interface")


def srl_topology(
    env, parameters: dict | RoutingParameters | None = None, *, as_frr: bool = False
) -> tuple[dict, set[tuple[str, str, int]]]:
    """Build an upstream topology from existing SRL addresses and BGP peers.

    With ``as_frr``, the design is rendered as FRR with ``ethN`` names for
    static analysis.
    """
    capabilities = getattr(env, "ROUTING_PARAMETER_KINDS", frozenset())
    if (
        env.backend != "containerlab"
        or "bgp_exports" not in capabilities
        or not capabilities <= {"bgp_exports"}
        or not env.routing_documents
    ):
        raise ValueError(
            "SR Linux netlab construction requires Containerlab BGP export capability and routing documents"
        )

    solved = RoutingParameters.model_validate(parameters or {})
    if any(values for kind, values in solved if kind != "bgp_exports"):
        raise ValueError("SR Linux netlab construction supports BGP exports only")

    nodes = {}
    ports: dict[_Port, dict] = {}
    documents = {}
    peer_rows = defaultdict(list)
    for name, raw in env.routing_documents.items():
        document = srl_config_document(raw) if isinstance(raw, str) else raw
        documents[name] = document
        node, bgp = _srl_node(name, document)
        nodes[name] = node
        _srl_ports(name, document, ports)
        for neighbor in bgp.get("neighbor", []):
            peer = str(IPv4Address(neighbor["peer-address"]))
            remote_asn = int(neighbor["peer-as"])
            if remote_asn == node["bgp.as"]:
                raise ValueError(
                    "SR Linux netlab construction supports eBGP peers only"
                )
            peer_rows[name].append((peer, remote_asn))
        if len({peer for peer, _ in peer_rows[name]}) != len(peer_rows[name]):
            raise ValueError(f"Duplicate SR Linux BGP peer on {name!r}")

    if not nodes:
        raise ValueError("No SR Linux BGP routing documents available")
    links, endpoints = _peer_links(nodes, ports, peer_rows, env)
    _bind_exports(nodes, endpoints, solved)
    topology = {
        "name": "nika-srl-bgp",
        "provider": "clab",
        "defaults.device": "srlinux",
        "defaults.sources.list": ["package:topology-defaults.yml"],
        "defaults.const.MAX_NODE_ID_LENGTH": 63,
        "defaults.const.MAX_NODE_ID": max(150, len(nodes) + 1),
        "addressing.mgmt.ipv4": "172.31.0.0/16",
        "plugin": ["bgp.policy"],
        "bgp": {
            "advertise_loopback": False,
            "advertise_roles": [],
            "next_hop_self": False,
            "sessions": {"ipv4": ["ebgp"], "ipv6": []},
            "activate": {"ipv4": ["ebgp"], "ipv6": []},
        },
        "nodes": nodes,
        "links": links,
    }
    if as_frr:
        _project_frr(topology, documents)
    return topology, set(endpoints)


def frr_interface(name: str) -> str:
    """Map SR Linux ``ethernet-1/N`` to the ``eth(N-1)`` name of its rendering."""
    match = re.fullmatch(r"ethernet-1/([0-9]+)", name)
    if match is None:
        raise ValueError(f"Unsupported SR Linux interface {name}")
    return f"eth{int(match[1]) - 1}"


def generate_srl_configs(
    env, parameters, directory: Path, *, as_frr=False, changes=()
) -> dict[str, str]:
    """Compile SR Linux BGP completion to per-node netlab operation YAML.

    With ``as_frr``, return the design's FRR rendering for static analysis.
    """
    topology, expected = srl_topology(env, parameters, as_frr=as_frr)
    # The pinned upstream SRL BGP template repeats its YAML afi-safi key when
    # both node families are present. Keep the IPv4 routing scope explicit and
    # retain the original IPv6 interface configuration without enabling IPv6 BGP.
    for node in topology["nodes"].values():
        node["loopback"].pop("ipv6", None)
    for link in topology["links"]:
        for endpoint in link["interfaces"]:
            endpoint.pop("ipv6", None)
    configs, model = run_netlab(topology, directory, changes)
    actual = {
        (name, peer["ipv4"], peer["as"])
        for name, node in model["nodes"].items()
        for peer in node.get("bgp", {}).get("neighbors", [])
    }
    if actual != expected:
        raise ValueError("netlab-derived SR Linux peers differ from the fixed sketch")
    origins = {
        (name, prefix["ipv4"])
        for name, node in model["nodes"].items()
        for prefix in node.get("bgp", {}).get("advertise", [])
    }
    if origins != {
        (node, prefix) for prefix, node in env.bgp_origin_prefixes().items()
    }:
        raise ValueError("netlab-derived SR Linux origins differ from the fixed sketch")
    expected_interfaces = {
        (endpoint["node"], endpoint["ifname"], endpoint["ipv4"], endpoint.get("ipv6"))
        for link in topology["links"]
        for endpoint in link["interfaces"]
    }
    actual_interfaces = {
        (name, interface["ifname"], interface["ipv4"], interface.get("ipv6"))
        for name, node in model["nodes"].items()
        for interface in node.get("interfaces", [])
    }
    if actual_interfaces != expected_interfaces:
        raise ValueError(
            "netlab-derived SR Linux interface addresses differ from the fixed sketch"
        )
    expected_loopbacks = {
        (name, node["loopback"]["ipv4"], node["loopback"].get("ipv6"))
        for name, node in topology["nodes"].items()
    }
    actual_loopbacks = {
        (name, node["loopback"]["ipv4"], node["loopback"].get("ipv6"))
        for name, node in model["nodes"].items()
    }
    if actual_loopbacks != expected_loopbacks:
        raise ValueError(
            "netlab-derived SR Linux system0 addresses differ from the fixed sketch"
        )
    if as_frr:
        return configs
    return retain_srl_attributes(configs, env.routing_documents)


def retain_srl_attributes(configs, documents):
    """Keep existing attributes unavailable in the pinned routing templates.

    The IPv4 routing generator owns peers, origins and policies. Preserve the
    sketch's IPv6 interface addressing and explicit IGP ECMP capacity; neither
    requires a second protocol or policy renderer.
    """
    for name, text in configs.items():
        output = load_yaml(text)
        for interface in documents[name]["srl_nokia-interfaces:interface"]:
            for sub in interface["subinterface"]:
                if "ipv6" in sub:
                    output["operations"].append(
                        {
                            "operation": "update",
                            "path": f"/interface[name={interface['name']}]/subinterface[index={sub['index']}]",
                            "value": {"ipv6": sub["ipv6"]},
                        }
                    )
        for instance in documents[name]["srl_nokia-network-instance:network-instance"]:
            for protocol in ("isis", "ospf"):
                value = instance.get("protocols", {}).get(
                    f"srl_nokia-{protocol}:{protocol}", {}
                )
                for igp in value.get("instance", []):
                    if "max-ecmp-paths" in igp:
                        # The pinned OSPF template names its process 1.
                        process_name = "1" if protocol == "ospf" else igp["name"]
                        output["operations"].append(
                            {
                                "operation": "update",
                                "path": f"/network-instance[name={instance['name']}]/protocols/{protocol}/instance[name={process_name}]",
                                "value": {"max-ecmp-paths": igp["max-ecmp-paths"]},
                            }
                        )
        configs[name] = yaml.safe_dump(output, sort_keys=False)
    return configs
