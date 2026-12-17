"""Evaluate validation intents against collected FRR and Linux observations."""

from __future__ import annotations

import json
from ipaddress import IPv4Address, IPv4Network
from time import perf_counter
from typing import Any

from nika.net_env.contract import (
    NetworkEntity,
    ValidationContract,
    ValidationIntent,
    ValidationReport,
    ValidationResult,
)
from nika.net_env.routing.igp.frr import isis_net_from_router_id
from nika.net_env.routing.igp.plan import RoutingPlan
from nika.probes.collection import (
    VerifyCollection,
    VerifyCommand,
    collect_verify_commands,
)
from nika.probes.exec import exec_or_empty
from nika.probes.routing import frr_bgp_established_peers, frr_ospf_full_router_ids
from nika.runtime.base import LabRuntime
from nika.service.pingmesh.parser import parse_ping_output


def probe_address(destination: NetworkEntity) -> str:
    address = destination.address
    if not address:
        raise ValueError(f"entity {destination.name!r} has no address")
    return (
        str(IPv4Network(address).network_address + 1)
        if destination.kind == "prefix"
        else address.split("/")[0]
    )


def intent_command(intent: ValidationIntent) -> VerifyCommand:
    required = intent.level == "required"
    if intent.route_next_hops is not None:
        return VerifyCommand(
            intent.route_next_hops.node,
            f"vtysh -c 'show ip route {'' if intent.route_next_hops.vrf == 'default' else 'vrf ' + intent.route_next_hops.vrf + ' '}{intent.route_next_hops.prefix} json'",
            20,
            required=required,
        )
    if intent.bgp_route is not None:
        return VerifyCommand(
            intent.bgp_route.node,
            f"vtysh -c 'show bgp ipv4 unicast {intent.bgp_route.prefix} json'",
            20,
            required=required,
        )
    if intent.route_policy is not None:
        return VerifyCommand(
            intent.route_policy.node,
            f"vtysh -c 'show bgp ipv4 unicast neighbors {intent.route_policy.remote_address} advertised-routes json'",
            20,
            required=required,
        )
    if intent.property == "adjacency":
        assert intent.adjacency is not None
        command = (
            "vtysh -c 'show bgp summary json'"
            if intent.adjacency.protocol == "bgp"
            else (
                "vtysh -c 'show isis neighbor'"
                if intent.adjacency.protocol == "isis"
                else "vtysh -c 'show ip ospf neighbor'"
            )
        )
        return VerifyCommand(intent.adjacency.local_node, command, required=required)
    assert intent.source is not None and intent.destination is not None
    source = (
        intent.source.name
        if intent.source.kind in {"node", "endpoint"}
        else intent.source.node
    )
    if not source:
        raise ValueError(
            f"entity {intent.source.name!r} cannot be used as a runtime source"
        )
    target = probe_address(intent.destination)
    if intent.property == "waypoint":
        source_address = f"-s {intent.source.address} " if intent.source.address else ""
        protocol = "-I " if intent.traffic and intent.traffic.protocol == "icmp" else ""
        return VerifyCommand(
            source,
            f"traceroute {protocol}{source_address}-n -m 32 -w 1 -q 1 {target}",
            40,
            required=required,
        )
    assert intent.traffic is not None
    if intent.traffic.protocol in {"tcp", "udp"}:
        flag = "-u " if intent.traffic.protocol == "udp" else ""
        return VerifyCommand(
            source,
            f"nc -z {flag}-w 2 {target} {intent.traffic.destination_port} && echo PORT_OPEN",
            10,
            required=required,
        )
    source_address = f"-I {intent.source.address} " if intent.source.address else ""
    return VerifyCommand(
        source, f"ping {source_address}-c 1 -W 2 {target}", 15, required=required
    )


def intent_commands(contract: ValidationContract) -> list[VerifyCommand]:
    """Declare executable requests; unsupported entities get per-intent errors."""
    commands = []
    for intent in contract.intents:
        try:
            commands.append(intent_command(intent))
            if intent.route_policy is not None:
                commands.append(
                    VerifyCommand(
                        intent.route_policy.node,
                        f"vtysh -c 'show bgp ipv4 unicast {intent.route_policy.prefix} json'",
                        20,
                    )
                )
            if (
                intent.adjacency is not None
                and intent.adjacency.route_reflector_client is not None
            ):
                commands.append(
                    VerifyCommand(
                        intent.adjacency.local_node,
                        "vtysh -c 'show bgp neighbors json'",
                    )
                )
        except ValueError:
            # The evaluator reports this intent's declaration error while
            # retaining evidence from the remaining valid requests.
            continue
    return commands


def selected_bgp_path(path):
    best = path.get("bestpath")
    return (
        (isinstance(best, dict) and best.get("overall") is True)
        or best is True
        or path.get("multipath") is True
    )


def verify_frr_contract(
    runtime: LabRuntime | VerifyCollection,
    *,
    contract: ValidationContract,
    plan: RoutingPlan | None,
) -> ValidationReport:
    """Evaluate original requirements against observed runtime behavior."""
    collected = (
        runtime
        if isinstance(runtime, VerifyCollection)
        else collect_verify_commands(runtime, intent_commands(contract))
    )
    timed: set[tuple[str, str]] = set()
    results = [
        _verify_intent(collected, intent=intent, plan=plan, timed=timed)
        for intent in contract.intents
    ]
    return ValidationReport.from_results(contract, "frr-runtime", results)


def _verify_intent(
    runtime: VerifyCollection,
    *,
    intent: ValidationIntent,
    plan: RoutingPlan | None,
    timed: set[tuple[str, str]],
) -> ValidationResult:
    started = perf_counter()
    result = None
    observation_duration = 0.0
    request = None
    try:
        request = intent_command(intent)
        result = runtime.results[(request.node, request.command)]
        key = request.node, request.command
        observation_duration = 0 if key in timed else result.duration_ms
        timed.add(key)
        if result.error:
            raise ValueError(result.error)
        if intent.route_next_hops is not None:
            expected = intent.route_next_hops
            output = runtime.json(request.node, request.command)
            actual = {
                hop["ip"]
                for route in output.get(expected.prefix, [])
                if route.get("selected")
                and route.get("destSelected")
                and route.get("installed")
                for hop in route.get("nexthops", [])
                if hop.get("fib") and hop.get("active") and "ip" in hop
            }
            passed = bool(actual) and actual == set(expected.next_hops)
            evidence = {
                "observed_next_hops": sorted(actual),
                "expected_next_hops": list(expected.next_hops),
            }
            reason = (
                None
                if passed
                else "Installed next hops differ from the original requirement"
            )
        elif intent.property in {"bgp_route", "route_policy"}:
            output = runtime.json(request.node, request.command)
            if intent.bgp_route is not None:
                expected = intent.bgp_route
                selected = [
                    path
                    for path in output.get("paths", [])
                    if not expected.selected or selected_bgp_path(path)
                ]
                paths = [
                    path.get("aspath", {}).get("string", path.get("path", ""))
                    for path in selected
                ]
                evidence = {
                    "prefix": expected.prefix,
                    "observed_present": bool(selected),
                    "expected_present": expected.present,
                    "selected_as_paths": paths,
                    "expected_exit_asn": expected.exit_asn,
                    "expected_origin_asn": expected.origin_asn,
                }
                passed = expected.satisfied_by(path.split() for path in paths)
            else:
                expected = intent.route_policy
                if expected is None:
                    raise ValueError("Missing route policy")
                available = runtime.json(
                    expected.node,
                    f"vtysh -c 'show bgp ipv4 unicast {expected.prefix} json'",
                )
                if not any(
                    path.get("valid") and selected_bgp_path(path)
                    for path in available.get("paths", [])
                ):
                    raise ValueError(
                        "No valid selected input route exists to exercise the export requirement."
                    )
                if "advertisedRoutes" not in output:
                    raise ValueError(
                        "FRR did not return advertised-route observations."
                    )
                advertised = expected.prefix in output["advertisedRoutes"]
                passed = advertised == expected.permit
                evidence = {
                    "prefix": expected.prefix,
                    "peer": expected.peer,
                    "advertised": advertised,
                    "expected_permit": expected.permit,
                }
            reason = (
                None
                if passed
                else "observed routing behavior differs from the original requirement"
            )
        elif intent.property == "adjacency":
            passed, evidence, reason = _verify_adjacency(
                runtime, intent, request.command, result.output
            )
        elif intent.property == "waypoint":
            if plan is None:
                raise ValueError(
                    "Runtime waypoint checks require an explicit router/interface plan"
                )
            passed, evidence, reason = _verify_waypoint(
                request, result.output, intent, plan
            )
        else:
            passed, evidence, reason = _verify_connectivity(
                request, result.output, intent
            )
        status = "passed" if passed else "failed"
    except Exception as exc:  # noqa: BLE001 - one intent must not hide other evidence
        status = "error"
        evidence = (
            {
                "command": request.command,
                "source": request.node,
                "output": result.output,
                "returncode": result.returncode,
            }
            if request and result
            else {}
        )
        reason = str(exc)
    return ValidationResult(
        intent=intent.id,
        verifier="frr-runtime",
        status=status,
        evidence=evidence,
        reason=reason,
        duration_ms=observation_duration + (perf_counter() - started) * 1000,
    )


def _verify_connectivity(
    request: VerifyCommand, output: str, intent: ValidationIntent
) -> tuple[bool, dict[str, Any], str | None]:
    assert intent.source is not None
    assert intent.destination is not None
    assert intent.traffic is not None
    source, command = request.node, request.command
    target = probe_address(intent.destination)
    protocol = intent.traffic.protocol
    if protocol in {"tcp", "udp"}:
        assert intent.traffic.destination_port is not None
        reachable = "PORT_OPEN" in output
    else:
        stats = parse_ping_output(output)
        if stats.get("status") == "unknown":
            raise ValueError("unable to determine reachability from probe output")
        reachable = (stats.get("rx") or 0) > 0
    passed = reachable if intent.property == "reachability" else not reachable
    evidence = {
        "source": source,
        "target": target,
        "protocol": protocol,
        "destination_port": intent.traffic.destination_port,
        "command": command,
        "output": output,
        "observed_reachable": reachable,
    }
    reason = None if passed else f"observed_reachable={reachable}"
    return passed, evidence, reason


def _verify_adjacency(
    runtime: VerifyCollection,
    intent: ValidationIntent,
    command: str,
    output: str,
) -> tuple[bool, dict[str, Any], str | None]:
    assert intent.adjacency is not None
    adjacency = intent.adjacency
    if adjacency.protocol == "bgp":
        established = sorted(frr_bgp_established_peers(output))
        passed = adjacency.remote_address in established
        evidence = {
            "local_node": adjacency.local_node,
            "remote_node": adjacency.remote_node,
            "peer_address": adjacency.remote_address,
            "command": command,
            "output": output,
            "established_peers": established,
        }
        if passed and adjacency.route_reflector_client is not None:
            role_command = "vtysh -c 'show bgp neighbors json'"
            neighbors = json.loads(
                exec_or_empty(runtime, adjacency.local_node, role_command, timeout=20)
            )
            family = neighbors[adjacency.remote_address]["addressFamilyInfo"][
                "ipv4Unicast"
            ]
            observed_role = family.get("routeReflectorClient", False)
            passed = passed and observed_role == adjacency.route_reflector_client
            evidence.update(
                expected_rr_client=adjacency.route_reflector_client,
                observed_rr_client=observed_role,
            )
    elif adjacency.protocol == "ospf":
        # Router ID, priority and state precede the peer address. Excluding
        # those fields also handles a Router ID equal to another link's IP.
        peer_rows = "\n".join(
            line
            for line in output.splitlines()
            if adjacency.remote_address in line.split()[3:]
        )
        full_router_ids = frr_ospf_full_router_ids(peer_rows)
        remote_router_id = adjacency.remote_router_id or adjacency.remote_address
        passed = remote_router_id in full_router_ids
        evidence = {
            "local_node": adjacency.local_node,
            "remote_node": adjacency.remote_node,
            "peer_router_id": remote_router_id,
            "command": command,
            "output": output,
            "full_router_ids": sorted(full_router_ids),
        }
    else:
        neighbors = _parse_frr_isis_neighbors(output)
        if adjacency.remote_router_id is None:
            raise ValueError("Missing IS-IS peer router ID")
        expected_system_id = ".".join(
            isis_net_from_router_id(adjacency.remote_router_id).split(".")[2:-1]
        )
        matching = [
            neighbor
            for neighbor in neighbors
            if neighbor["system_id"].casefold()
            in {adjacency.remote_node.casefold(), expected_system_id.casefold()}
            and neighbor["interface"] == adjacency.local_interface
            and neighbor["level"] in {"2", "L2"}
            and neighbor["state"].casefold() == "up"
        ]
        passed = bool(matching)
        evidence = {
            "local_node": adjacency.local_node,
            "local_interface": adjacency.local_interface,
            "remote_node": adjacency.remote_node,
            "remote_interface": adjacency.remote_interface,
            "peer_system_id": expected_system_id,
            "command": command,
            "output": output,
            "neighbors": neighbors,
            "matching_level2_up_neighbors": matching,
            "semantic_oracle": "runtime",
        }
    return (
        passed,
        evidence,
        None
        if passed
        else "expected adjacency or declared RR/client relation was not satisfied",
    )


def _parse_frr_isis_neighbors(output: str) -> list[dict[str, str]]:
    """Parse the table from FRR ``show isis neighbor``.

    A valid header with no rows means there are no current neighbors. Output
    without the expected table header is a command or parser error and must not
    be mistaken for a legitimate down adjacency.
    """
    lines = output.splitlines()
    header_index = next(
        (
            index
            for index, line in enumerate(lines)
            if {"system", "id", "interface", "state"}.issubset(
                {field.casefold() for field in line.split()}
            )
        ),
        None,
    )
    if header_index is None:
        raise ValueError("malformed FRR IS-IS neighbor output: table header not found")

    neighbors: list[dict[str, str]] = []
    for line in lines[header_index + 1 :]:
        fields = line.split()
        if not fields:
            continue
        if len(fields) < 4 or fields[2].upper() not in {"1", "2", "L1", "L2"}:
            raise ValueError(f"malformed FRR IS-IS neighbor row: {line.strip()!r}")
        neighbors.append(
            {
                "system_id": fields[0],
                "interface": fields[1],
                "level": fields[2].upper(),
                "state": fields[3],
            }
        )
    return neighbors


def _verify_waypoint(
    request: VerifyCommand, output: str, intent: ValidationIntent, plan: RoutingPlan
) -> tuple[bool, dict[str, Any], str | None]:
    assert intent.source is not None
    assert intent.destination is not None
    assert intent.path is not None
    source, command = request.node, request.command
    target = probe_address(intent.destination)
    address_to_node: dict[str, str] = {}
    for node in plan.nodes:
        address_to_node[node.loopback] = node.device_name
        for interface in node.interfaces:
            address_to_node[interface.address] = node.device_name
    hops = []
    reached_target = False
    for line in output.splitlines():
        fields = line.split()
        for field in fields[1:]:
            try:
                address = str(IPv4Address(field))
            except ValueError:
                continue
            reached_target = reached_target or address == target
            node = address_to_node.get(address)
            if node and node not in hops:
                hops.append(node)
            break
    required = set(intent.path.must_traverse)
    forbidden = set(intent.path.must_avoid)
    passed = (
        reached_target and required.issubset(hops) and not forbidden.intersection(hops)
    )
    evidence = {
        "source": source,
        "target": target,
        "command": command,
        "output": output,
        "observed_nodes": hops,
        "reached_destination": reached_target,
        "must_traverse": list(intent.path.must_traverse),
        "must_avoid": list(intent.path.must_avoid),
    }
    reason = None if passed else "observed path did not satisfy the path constraint"
    return passed, evidence, reason
