"""Declare the v2 matrix and add fixed OSPF areas to Campus prompts."""

import json
import re
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from itertools import permutations

from nika.net_env.contract import ValidationIntent
from nika.net_env.native_routers import router_sketches

from nika.validation.batfish.kathara import startup_addresses
from nika.workflows.validation.benchmark_routing import build_benchmark_isp_experiment

from .published_clos.spec import build_routing_clos_experiment
from .specs import environment, incident_endpoints, prompt, variants


def ospf_networks(sketch):
    return {
        node: [
            (IPv4Network(prefix), area)
            for prefix, area in re.findall(
                r"(?m)^\s*network ([\d./]+) area ([\d.]+)$", config
            )
        ]
        for node, (config, _) in sketch.items()
    }


def bound_area(networks, node, address):
    (area,) = {
        value for network, value in networks[node] if IPv4Address(address) in network
    }
    return area


def physical_router_links(env, addressing):
    links = {}
    for node, port in sorted(addressing):
        if not port.startswith("eth"):
            continue
        interface = env.lab.machines[node].interfaces[int(port.removeprefix("eth"))]
        links.setdefault(interface.link.name, []).append((node, addressing[node, port]))
    return [items for items in links.values() if len(items) == 2]


def campus_areas(spec, env):
    networks = ospf_networks(router_sketches(env))
    links = []
    for intent in spec.healthy.intents:
        adj = intent.adjacency
        if not adj or adj.protocol != "ospf" or adj.local_node > adj.remote_node:
            continue
        area = bound_area(networks, adj.local_node, adj.local_address)
        if area != bound_area(networks, adj.remote_node, adj.remote_address):
            raise ValueError(
                f"OSPF area mismatch on {adj.local_node}/{adj.remote_node}"
            )
        links.append(
            {
                "nodes": [adj.local_node, adj.remote_node],
                "addresses": [adj.local_address, adj.remote_address],
                "area": area,
            }
        )
    return links


def model_prompt(spec, env):
    result = prompt(spec, env)
    if spec.scenario == "campus_lan":
        result["fixed_ospf_links"] = campus_areas(spec, env)
        result["fixed_ospf_networks"] = {
            node: [{"prefix": str(network), "area": area} for network, area in networks]
            for node, networks in ospf_networks(router_sketches(env)).items()
        }
    if getattr(env, "rpki", False):
        info = env.bgp_plan.inventory
        result["fixed_rpki"] = {
            "rtr": env._rpki_attachment,
            "reject_invalid_at": info["rov_observer"],
            "non_validating_observer": info["non_rov_observer"],
            "unauthorized_origins": info["leak_prefixes"],
            "instructions": [
                "Use the declared RTR cache for origin validation at the validating router.",
                "Keep the unauthorized origins unadvertised outside their origin AS in the healthy configuration.",
            ],
        }
    if getattr(env, "rtbh", False):
        info = env.bgp_plan.inventory
        result["fixed_rtbh"] = {
            "provider": info["rtbh_provider_device"],
            "target_prefix": info["target_prefix"],
            "trigger_community": info["blackhole_community"],
            "discard_next_hop": info["discard_next_hop"],
            "instructions": [
                "Accept tagged blackhole requests for the target at the provider.",
                "Keep the blackhole request inactive and the target reachable in the healthy configuration.",
            ],
        }
    return result


def block_a(manifest):
    yield from variants(manifest)


def isp_variant(scenario, igp, bgp_mode, *, platform="frr", rpki=False):
    return build_benchmark_isp_experiment(
        {
            "scenario": scenario,
            "deployment": {
                "backend": "containerlab"
                if platform in {"nokia_srlinux", "sonic"}
                else "kathara",
                "igp": igp,
                "bgp_mode": bgp_mode,
                "device_profile": platform,
                "rpki": rpki,
            },
            "supported": True,
            "benchmark_cases": [],
        }
    )


def sonic_supplement():
    yield "isp-sonic", isp_variant("isp_dfn-bwin", "ospf", "ebgp", platform="sonic")
    yield "isp-isis-sonic", isp_variant("isp_abilene", "isis", "none", platform="sonic")


def rpki_variant():
    spec = isp_variant("isp_abilene_ebgp_rpki", "ospf", "ebgp", rpki=True)
    plan = environment(spec).bgp_plan
    design = plan.inventory
    guarded_exports = tuple(
        ValidationIntent.model_validate(
            {
                "id": f"rpki.export.{session.local_device}.{session.remote_device}.{prefix.replace('/', '-')}",
                "description": "The leaker's local copy must stay within its AS.",
                "property": "route_policy",
                "expected": "policy_compliant",
                "route_policy": {
                    "node": session.local_device,
                    "peer": session.remote_device,
                    "remote_address": session.remote_ip,
                    "prefix": prefix,
                    "permit": False,
                },
            }
        )
        for session in plan.sessions
        if session.local_device == design["leaker_device"]
        and session.session_type == "ebgp"
        for prefix in design["leak_prefixes"]
    )

    def correct(contract):
        intents = []
        for intent in contract.intents:
            if intent.id.startswith(("rpki.rov_observer.", "rpki.non_rov_observer.")):
                origin = (
                    design["legitimate_origin_asn"]
                    if intent.bgp_route.node == design["rov_observer"]
                    else None
                )
                intent = intent.model_copy(
                    update={
                        "description": "The legitimately originated route must remain selected.",
                        "expected": "selected",
                        "bgp_route": intent.bgp_route.model_copy(
                            update={"present": True, "origin_asn": origin}
                        ),
                    }
                )
            intents.append(intent)
        return contract.model_copy(update={"intents": tuple(intents) + guarded_exports})

    return spec.model_copy(
        update={
            "healthy": correct(spec.healthy),
            "incidents": tuple(
                item.model_copy(update={"requirements": correct(item.requirements)})
                for item in spec.incidents
            ),
        }
    )


def block_c():
    yield "isp-isis-frr", isp_variant("isp_abilene", "isis", "none")
    yield "isp-ibgp-frr", isp_variant("isp_dfn-bwin", "ospf", "ibgp_rr")
    yield "isp-rpki-frr", rpki_variant()
    yield "isp-rtbh-frr", isp_variant("isp_abilene_ebgp_rtbh", "ospf", "ebgp")
    yield (
        "isp-srl",
        isp_variant("isp_dfn-bwin", "ospf", "ebgp", platform="nokia_srlinux"),
    )
    yield (
        "isp-isis-srl",
        isp_variant("isp_abilene", "isis", "none", platform="nokia_srlinux"),
    )


def scaled_campus(base, size):
    spec = base.model_copy(
        update={"topo_size": size, "failure_checks": (), "counterexamples": ()}
    )
    env = environment(spec)
    sketch = router_sketches(env)
    addressing = {
        (node, interface): str(IPv4Interface(address).ip)
        for node, (_, script) in sketch.items()
        for address, interface in startup_addresses(script)
    }
    router_ids = {
        node: re.search(r"(?m)^\s*router-id ([\d.]+)$", config)[1]
        for node, (config, _) in sketch.items()
    }
    areas = ospf_networks(sketch)
    template = next(item for item in spec.healthy.intents if item.adjacency)
    adjacency_edges = {}
    for endpoints in physical_router_links(env, addressing):
        (left, a), (right, b) = endpoints
        for local, remote, local_ip, remote_ip in (
            (left, right, a, b),
            (right, left, b, a),
        ):
            area = bound_area(areas, local, local_ip)
            if area != bound_area(areas, remote, remote_ip):
                raise ValueError(f"OSPF area mismatch on {local}/{remote}")
            adjacency_edges[(local, remote)] = template.model_copy(
                update={
                    "id": f"adj.{local}.{remote}",
                    "adjacency": template.adjacency.model_copy(
                        update={
                            "local_node": local,
                            "remote_node": remote,
                            "local_address": local_ip,
                            "remote_address": remote_ip,
                            "local_router_id": router_ids[local],
                            "remote_router_id": router_ids[remote],
                            "ospf_area": str(IPv4Address(int(area))),
                        }
                    ),
                }
            )
    reach = next(
        item for item in spec.healthy.intents if item.property == "reachability"
    )
    gateways = {
        node: address for (node, port), address in addressing.items() if port == "br0"
    }
    probes = tuple(
        reach.model_copy(
            update={
                "id": f"reach.{source}.{target}",
                "source": reach.source.model_copy(
                    update={"name": source, "address": gateways[source]}
                ),
                "destination": reach.destination.model_copy(
                    update={"name": target, "address": gateways[target]}
                ),
            }
        )
        for source, target in permutations(sorted(gateways), 2)
    )
    healthy = spec.healthy.model_copy(
        update={"intents": tuple(adjacency_edges.values()) + probes}
    )
    incidents = []
    for incident in spec.incidents:
        edge = {node for node, _ in incident_endpoints(env, incident)}
        remaining = tuple(
            item for peers, item in adjacency_edges.items() if set(peers) != edge
        )
        # The backbone retains its alternate core path. A distribution
        # router with no remaining IGP link loses access to the backbone.
        connected = {
            node for peers in adjacency_edges if set(peers) != edge for node in peers
        }
        probes_in_state = tuple(
            item
            if {item.source.name, item.destination.name} <= connected
            else item.model_copy(
                update={"property": "isolation", "expected": "unreachable"}
            )
            for item in probes
        )
        requirements = incident.requirements.model_copy(
            update={
                "intents": remaining + probes_in_state,
            }
        )
        incidents.append(incident.model_copy(update={"requirements": requirements}))
    return spec.model_copy(update={"healthy": healthy, "incidents": tuple(incidents)})


def scaled_enterprise(base, size):
    spec = base.model_copy(
        update={"topo_size": size, "failure_checks": (), "counterexamples": ()}
    )
    env = environment(spec)
    branches = sorted(site for site in env._edges if site.startswith("br"))

    # Each declared branch shares the original three underlay/overlay policies.
    def branch_entity(entity, branch):
        if "br1" not in entity.name:
            return entity
        node = entity.name.replace("br1", branch)
        if node == f"{branch}_edge":
            provider = next(
                provider
                for provider, wan in env._edges["br1"].wan.items()
                if str(IPv4Interface(wan[0]).ip) == entity.address
            )
            address = str(IPv4Interface(env._edges[branch].wan[provider][0]).ip)
        else:
            address = next(
                str(IPv4Interface(address).ip)
                for address, _ in startup_addresses(
                    env.lab.fs.readtext(f"{node}.startup")
                )
            )
        return entity.model_copy(update={"name": node, "address": address})

    def expand(contract):
        return contract.model_copy(
            update={
                "intents": tuple(
                    intent.model_copy(
                        update={
                            "id": intent.id.replace("br1", branch)
                            if "br1" in intent.id
                            else f"{intent.id}.{branch}",
                            "source": branch_entity(intent.source, branch),
                            "destination": branch_entity(intent.destination, branch),
                        }
                    )
                    for branch in branches
                    for intent in contract.intents
                )
            }
        )

    behavior = []
    for branch in branches:
        for requirement in spec.behavior:
            data = json.loads(requirement.model_dump_json().replace("br1", branch))
            if requirement.node == "hq_edge":
                lan = next(
                    lan for lan in env.spec.sites[branch].lans if lan.vrf == "vrf_corp"
                )
                data["prefix"] = lan.prefix
            behavior.append(type(requirement).model_validate(data))
    completion = spec.completion.model_copy(
        update={"requirements": tuple(i.id for i in behavior)}
    )
    primary_provider = env.spec.sites["hq"].wan_providers[0]
    primary_wan = env._edges["hq"].wan[primary_provider][3]
    incidents = tuple(
        incident.model_copy(
            update={
                "intf_name": primary_wan,
                "requirements": expand(incident.requirements),
                "runtime_requirements": expand(incident.runtime_requirements),
            }
        )
        for incident in spec.incidents
    )
    return spec.model_copy(
        update={
            "healthy": expand(spec.healthy),
            "runtime_requirements": expand(spec.runtime_requirements),
            "behavior": tuple(behavior),
            "completion": completion,
            "incidents": incidents,
        }
    )


def block_b(baseline):
    for size, isp in (("m", "isp_geant"), ("l", "isp_germany50")):
        yield f"clos-{size}-frr", build_routing_clos_experiment(size)
        yield f"campus-{size}-frr", scaled_campus(baseline["campus-frr"], size)
        yield (
            f"enterprise-{size}-frr",
            scaled_enterprise(baseline["enterprise-frr"], size),
        )
        yield f"isp-{size}-frr", isp_variant(isp, "ospf", "ebgp")
