"""Evaluate existing adjacency and ICMP predicates on native SR Linux."""

from __future__ import annotations

import json
import shlex
from ipaddress import IPv4Network

from nika.net_env.contract import (
    AdjacencyExpectation,
    ValidationContract,
    ValidationIntent,
    ValidationReport,
)
from nika.net_env.routing.fib import SRL_FIB_COMMAND, srl_fib
from nika.net_env.routing.igp.ifaces import srl_subinterface
from nika.net_env.vendor_validation import (
    check_next_hops,
    check_selected_paths,
    evaluate_observations,
)
from nika.probes.collection import (
    CommandResult,
    VerifyCommand,
    collect_verify_commands,
)
from nika.service.pingmesh.parser import parse_ping_output

SRL_BGP_RIB_COMMAND = (
    'sr_cli "info from state network-instance default bgp-rib | as json"'
)


def selected_as_paths(data, prefix):
    """Read best/forwarding paths and their attributes from the SR Linux BGP RIB."""
    (instance,) = data["network-instance"]
    rib = instance["bgp-rib"]
    attributes = {
        str(a["index"]): a for a in rib.get("attr-sets", {}).get("attr-set", [])
    }
    paths = []
    for family in rib.get("afi-safi", []):
        if family["afi-safi-name"].split(":")[-1] != "ipv4-unicast":
            continue
        for route in (
            family.get("ipv4-unicast", {}).get("local-rib", {}).get("route", [])
        ):
            if route["prefix"] != prefix or not (
                route.get("best-route") or route.get("used-route")
            ):
                continue
            attr = attributes[str(route["attr-id"])]
            segments = sorted(
                attr.get("as-path", {}).get("segment", []),
                key=lambda s: s["as-path-index"],
            )
            if any(s["type"] != "as-sequence" for s in segments):
                raise ValueError("AS selection checks require sequence AS paths")
            paths.append(tuple(int(asn) for s in segments for asn in s["member"]))
    return paths


def _request(intent: ValidationIntent) -> VerifyCommand | str:
    if intent.bgp_route:
        return VerifyCommand(intent.bgp_route.node, SRL_BGP_RIB_COMMAND, 30)
    if intent.route_next_hops:
        return VerifyCommand(intent.route_next_hops.node, SRL_FIB_COMMAND, 30)
    if intent.adjacency:
        protocol = intent.adjacency.protocol
        if protocol not in {"bgp", "isis", "ospf"}:
            return "Unsupported SR Linux protocol"
        return VerifyCommand(
            intent.adjacency.local_node,
            f'sr_cli "info from state network-instance default protocols {protocol} | as json"',
            30,
        )
    if (
        intent.property not in {"reachability", "isolation"}
        or not intent.traffic
        or intent.traffic.protocol != "icmp"
    ):
        return "Unsupported SR Linux runtime predicate"
    source, destination = intent.source, intent.destination
    if (
        not source
        or not destination
        or source.kind != "node"
        or destination.kind != "node"
        or not source.address
        or not destination.address
    ):
        return "SR Linux ICMP checks require addressed router nodes"
    command = shlex.join(
        [
            "ip",
            "netns",
            "exec",
            "srbase-default",
            "ping",
            "-n",
            "-c",
            "3",
            "-W",
            "1",
            "-I",
            source.address,
            destination.address,
        ]
    )
    return VerifyCommand(source.name, command, 15)


def _bgp_matches(
    adjacency: AdjacencyExpectation, state: dict, expected_up: bool
) -> bool:
    peer = next(
        (
            p
            for p in state.get("neighbor", [])
            if p["peer-address"] == adjacency.remote_address
        ),
        {},
    )
    if peer.get("session-state") != "established":
        return not expected_up
    return (
        expected_up
        and state["autonomous-system"] == adjacency.local_asn
        and peer["peer-as"] == adjacency.remote_asn
        and (
            adjacency.route_reflector_client is None
            or peer["route-reflector"]["client"] == adjacency.route_reflector_client
        )
    )


def _igp_up(adjacency: AdjacencyExpectation, state: dict, plan) -> bool:
    if plan is None:
        raise ValueError("IGP checks require the fixed original interface bindings")
    node = next(n for n in plan.nodes if n.device_name == adjacency.local_node)
    (interface,) = [i for i in node.interfaces if i.address == adjacency.local_address]
    (instance,) = [i for i in state["instance"] if i["name"] in {"default", "1"}]
    name = srl_subinterface(interface.name)
    if adjacency.protocol == "isis":
        return any(
            peer.get("state") == "up"
            and peer.get("neighbor-ipv4") == adjacency.remote_address
            for row in instance["interface"]
            if row["interface-name"] == name
            for peer in row.get("adjacency", [])
        )
    else:
        # Moving the last interface can remove the expected area.
        expected_area = adjacency.ospf_area or "0.0.0.0"
        return any(
            peer.get("adjacency-state", "").split(":")[-1] == "full"
            and peer.get("address") == adjacency.remote_address
            and peer.get("router-id") == adjacency.remote_router_id
            for area in instance["area"]
            if area["area-id"] == expected_area
            for row in area["interface"]
            if row["interface-name"] == name
            for peer in row.get("neighbor", [])
        )


def verify_srl_contract(
    runtime, *, contract: ValidationContract, plan=None
) -> ValidationReport:
    requests = {intent.id: _request(intent) for intent in contract.intents}
    collected = collect_verify_commands(
        runtime,
        [query for query in requests.values() if isinstance(query, VerifyCommand)],
    )
    # The collector shares one protocol query across all peers on a node.
    protocols = {}

    def check(
        intent: ValidationIntent,
        request: VerifyCommand,
        result: CommandResult,
        evidence: dict[str, object],
    ) -> bool:
        if result.error:
            raise ValueError(result.error)
        if route := intent.bgp_route:
            paths = selected_as_paths(json.loads(result.output), route.prefix)
            passed = check_selected_paths(route, paths, evidence)
        elif hops := intent.route_next_hops:
            routes = srl_fib(json.loads(result.output))
            prefix = IPv4Network(hops.prefix)
            actual = {
                h.gateway
                for r in routes
                if r.prefix == prefix and not r.discard
                for h in r.hops
                if h.gateway
            }
            passed = check_next_hops(hops, actual, evidence)
        elif adjacency := intent.adjacency:
            key = request.node, adjacency.protocol
            if key not in protocols:
                protocols[key] = json.loads(result.output)["network-instance"][0][
                    "protocols"
                ][adjacency.protocol]
            state = protocols[key]
            expected_up = intent.expected == "established"
            if adjacency.protocol == "bgp":
                passed = _bgp_matches(adjacency, state, expected_up)
            else:
                passed = _igp_up(adjacency, state, plan) == expected_up
        else:
            status = parse_ping_output(result.output).get("status")
            if status is None or status == "unknown":
                raise ValueError("No valid ICMP probe result")
            passed = (status == "ok") == (intent.property == "reachability")
        if (intent.adjacency or intent.bgp_route) and result.returncode:
            raise ValueError("SR Linux state query failed")
        return passed

    return evaluate_observations(contract, "srl-runtime", requests, collected, check)
