"""Authored requirements for the registered small, three-tier Clos."""

from itertools import permutations

from nika.workflows.validation.scenario_spec import ScenarioExperiment

# Small dc_clos interface addresses and ASNs, declared independently of rendering.
SUPER = "super_spine_router_0"
SPINES = ("spine_router_0_0", "spine_router_0_1")
LEAVES = ("leaf_router_0_0", "leaf_router_0_1")
LINKS = (
    (SUPER, SPINES[0], 0, 65000, 65100),
    (SUPER, SPINES[1], 2, 65000, 65101),
    (SPINES[0], LEAVES[0], 4, 65100, 65200),
    (SPINES[0], LEAVES[1], 6, 65100, 65201),
    (SPINES[1], LEAVES[0], 8, 65101, 65200),
    (SPINES[1], LEAVES[1], 10, 65101, 65201),
)
ENDPOINTS = {
    "client_0": "192.168.0.2",
    "dns_pod0": "10.0.0.2",
    "webserver0_pod0": "10.0.1.2",
}
UPLINK = (SPINES[0], LEAVES[0])


def clos_experiment(platform):
    adjacencies = []
    for left, right, address, left_as, right_as in LINKS:
        endpoints = ((left, address, left_as), (right, address + 1, right_as))
        for local, remote in permutations(endpoints):
            adjacencies.append(
                {
                    "id": f"adj.{local[0]}.{remote[0]}",
                    "description": "The direct eBGP session must establish.",
                    "property": "adjacency",
                    "expected": "established",
                    "adjacency": {
                        "protocol": "bgp",
                        "local_node": local[0],
                        "remote_node": remote[0],
                        "local_address": f"172.16.0.{local[1]}",
                        "remote_address": f"172.16.0.{remote[1]}",
                        "local_asn": local[2],
                        "remote_asn": remote[2],
                        "session_type": "ebgp",
                    },
                }
            )

    probes = [
        {
            "id": f"reach.{source}.{destination}",
            "description": "The fabric must carry traffic between the declared endpoints.",
            "property": "reachability",
            "expected": "reachable",
            "source": {
                "kind": "endpoint",
                "name": source,
                "node": source,
                "address": ENDPOINTS[source],
            },
            "destination": {
                "kind": "endpoint",
                "name": destination,
                "node": destination,
                "address": ENDPOINTS[destination],
            },
            "traffic": {"protocol": "icmp", "round_trip": True},
        }
        for source, destination in permutations(ENDPOINTS, 2)
    ]

    probes.extend(
        {
            "id": f"isolation.{source}.unowned",
            "description": "The fabric must not deliver traffic to the unowned test address.",
            "property": "isolation",
            "expected": "unreachable",
            "source": {
                "kind": "endpoint",
                "name": source,
                "node": source,
                "address": address,
            },
            "destination": {
                "kind": "endpoint",
                "name": "unowned",
                "address": "198.18.0.1",
            },
            "traffic": {"protocol": "icmp"},
        }
        for source, address in ENDPOINTS.items()
    )

    def contract(state, intents):
        return {
            "scenario": "dc_clos",
            "contract_id": f"fabric-{state}",
            "design_source": {
                "basis": "RFC 7938 direct eBGP and the registered small dc_clos topology"
            },
            "intents": sorted(intents, key=lambda item: item["id"]),
        }

    return ScenarioExperiment.model_validate(
        {
            "scenario": "dc_clos",
            "topo_size": "s",
            "deployment": {"device_profile": platform},
            "healthy": contract("healthy", adjacencies + probes),
            "completion": {
                "kind": "bgp_fabric",
                "origins": {
                    "192.168.0.0/24": SUPER,
                    "10.0.0.0/24": LEAVES[0],
                    "10.0.1.0/24": LEAVES[1],
                },
            },
            "incidents": [
                {
                    "name": "uplink-down",
                    "host_name": LEAVES[0],
                    "intf_name": "eth0",
                    "requirements": contract(
                        "uplink-down",
                        [
                            item
                            for item in adjacencies
                            if {
                                item["adjacency"]["local_node"],
                                item["adjacency"]["remote_node"],
                            }
                            != set(UPLINK)
                        ]
                        + probes,
                    ),
                }
            ],
        }
    )
