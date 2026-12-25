"""Shared intent, oracle checks, partial-write, and host-route filler helpers for P4Runtime faults."""

from __future__ import annotations

import copy
import ipaddress
import random
import re
import shlex
from pathlib import Path
from typing import Any

from nika.failures.support.oracle import (
    Check,
    OracleStep,
    all_of,
    contains,
    lacks,
    p4rt,
    shell,
)
from nika.failures.support.p4_oracle import summary_regex
from nika.failures.support.p4_runtime import lpm_prefix, other_group_id

_BLACKHOLE_P4 = Path(__file__).with_name("blackhole.p4")
CONTROLLER = "fabric_mgr"
CONTROLLER_LOG = "/var/log/p4rt/controller.log"


def declared_intent(net_env) -> dict:
    """The forwarding intent the controller installs, rebuilt from the topology.

    Playbooks target their steps from it so they build without a running lab;
    the controller writes the same deterministic intent at startup.
    """
    if (gw := net_env.p4_gateway_capability()) is not None:
        return gw.build_intent()
    if (fab := net_env.p4_fabric_capability()) is not None:
        return fab.build_intent()
    raise ValueError(f"{type(net_env).__name__} provides no P4 intent capability")


# The checks below match single JSON objects in the text, so they hold on both
# ``p4rt_exec`` output and the controller's compact view from ``switch_state``.


def _member_port(output: str, member_id: int) -> int | None:
    m = re.search(rf'"member_id":\s*{member_id},[^{{}}]*?"port":\s*(\d+)', output)
    return int(m.group(1)) if m else None


def _group_members(output: str, group_id: int) -> list[int] | None:
    m = re.search(rf'"group_id":\s*{group_id},\s*"member_ids":\s*\[([^\]]*)\]', output)
    return [int(x) for x in re.findall(r"\d+", m.group(1))] if m else None


def _route_group(output: str, prefix: str) -> int | None:
    m = re.search(rf'"prefix":\s*"{re.escape(prefix)}",\s*"group_id":\s*(\d+)', output)
    return int(m.group(1)) if m else None


def member_port_is(member_id: int, port: int) -> Check:
    return Check(
        f"member {member_id} forwards to port {port}",
        lambda o: _member_port(o, member_id) == port,
    )


def member_defined(member_id: int) -> Check:
    return Check(
        f"member {member_id} is programmed",
        lambda o: _member_port(o, member_id) is not None,
    )


def group_has(group_id: int, member_id: int, present: bool = True) -> Check:
    def check(output: str) -> bool:
        members = _group_members(output, group_id)
        return bool(members) and (member_id in members) == present

    verb = "contains" if present else "still has members but not"
    return Check(f"group {group_id} {verb} member {member_id}", check)


def route_group_is(prefix: str, group_id: int) -> Check:
    return Check(
        f"route {prefix} uses group {group_id}",
        lambda o: _route_group(o, prefix) == group_id,
    )


def mismatch(switch: str, kind: str) -> Check:
    return contains(
        summary_regex(switch, rf'"mismatches":\s*\[[^\]]*"{kind}"'),
        f"the read flags an intent mismatch in {kind}",
    )


# ``p4rt_exec read`` prints every member, counter, and table row, so on large
# switches the head/tail-truncated tool output hides the groups and routes. The
# controller's own CLI piped through a JSON filter shows just the forwarding
# state; the lock serializes it with ``p4rt_exec`` like every manager client.
_FORWARDING_VIEW = (
    'import json, sys; s = sys.argv[1]; v = json.load(sys.stdin)["switches"][s]; '
    'print(json.dumps({s: {"mismatches": v["mismatches"]}, '
    '"members": [{"member_id": m["member_id"], "port": m["port"]} '
    'for m in v["members"]], "groups": v["groups"], "ipv4_lpm": v["ipv4_lpm"]}))'
)


def switch_state(switch: str, purpose: str, *checks: Check) -> OracleStep:
    """Evidence from the live members, groups, and routes of one switch."""
    from nika.net_env.utils.kathara.p4_fabric import MANAGER
    from nika.service.kathara.bmv2_api import LOCK_FILE

    return shell(
        CONTROLLER,
        f"flock -w 80 {LOCK_FILE} python3 {MANAGER} read --switch {switch} "
        f"| python3 -c {shlex.quote(_FORWARDING_VIEW)} {switch}",
        purpose,
        all_of(*checks),
        evidence=True,
        timeout=90,
    )


def bmv2_running(switch: str) -> OracleStep:
    return shell(
        switch,
        "pgrep -af '[s]imple_switch' | grep -v -e '<defunct>' -e '^[0-9]* \\[' "
        "|| echo NO_PROCESS",
        f"Check that the BMv2 dataplane on {switch} is running.",
        all_of(
            contains(r"simple_switch", "a simple_switch process is running"),
            lacks(r"^NO_PROCESS$"),
        ),
    )


def intent_drift(switch: str, kind: str) -> OracleStep:
    """The ``read`` summary flags *switch* as diverging from the intent in *kind*."""
    return p4rt(
        "read",
        "Compare every switch's live P4Runtime state with the controller intent.",
        mismatch(switch, kind),
    )


def scope_ping(intent: dict, switch: str, dst: dict | None = None) -> list[OracleStep]:
    """Probe across *switch* from one of its attached hosts, when it has one."""
    local = attached_endpoints(intent, switch)
    if not local:
        return []
    src = local[0]
    remote = [e for e in intent.get("endpoints") or [] if e not in local]
    dst = dst or next(
        (e for e in remote if e.get("role") != src.get("role")),
        remote[0] if remote else None,
    )
    if dst is None:
        return []
    return [
        shell(
            src["name"],
            f"ping -c 3 -W 1 {dst['ip']} 2>&1 | tail -3",
            f"Probe {dst['name']} ({dst['ip']}) from {src['name']} through {switch}.",
            contains(r" 0 received|100% packet loss", "every probe is lost"),
        )
    ]


def attached_endpoints(intent: dict, switch: str) -> list[dict]:
    """End hosts that are direct next hops of *switch*."""
    peers = {str(m.get("peer")) for m in intent["switches"][switch]["members"]}
    return [e for e in intent.get("endpoints") or [] if e["name"] in peers]


def endpoint_in(intent: dict, prefix: str, exclude: list[str]) -> dict | None:
    """An end host covered by *prefix*, other than the names in *exclude*."""
    net = ipaddress.ip_network(prefix, strict=False)
    return next(
        (
            e
            for e in intent.get("endpoints") or []
            if ipaddress.ip_address(e["ip"]) in net and e["name"] not in exclude
        ),
        None,
    )


def partial_write_intent(intent: dict, pair: dict) -> dict:
    """The re-derived intent: both routes' selector-group IDs exchanged.

    Group ``victim`` now carries the host route's next hops and vice versa,
    and each route points at the other ID, so forwarding is unchanged.
    """
    updated = copy.deepcopy(intent)
    state = updated["switches"][pair["switch"]]
    members = {
        pair["victim_group"]: pair["host_members"],
        pair["host_group"]: pair["victim_members"],
    }
    for group in state["groups"]:
        if int(group["group_id"]) in members:
            group["member_ids"] = list(members[int(group["group_id"])])
    moved = {
        pair["victim_prefix"]: pair["host_group"],
        pair["host_prefix"]: pair["victim_group"],
    }
    for route in state["ipv4_lpm"]:
        if route["prefix"] in moved:
            route["group_id"] = moved[route["prefix"]]
    return updated


# Pools for the stray host routes that fill the table, tried in order until one
# overlaps nothing the fabric routes.
_HOST_ROUTE_POOLS = ("10.128.0.0/16", "10.192.0.0/16", "172.20.0.0/16")


def _host_route_filler(intent: dict, switch: str, count: int) -> list[str]:
    """``count`` /32 host routes from one tenant-sized pool outside the fabric.

    A run such as ``198.0.0.1, 198.0.1.1, ...`` reads as generated on its own;
    scattered host routes inside one pool look like a host-route leak.
    """
    routed = [
        ipaddress.ip_network(entry["prefix"], strict=False)
        for entry in (
            entry
            for node in (intent.get("switches") or {}).values()
            for entry in node.get("ipv4_lpm") or []
        )
        if entry.get("prefix") and not entry["prefix"].endswith("/0")
    ]
    for pool in map(ipaddress.ip_network, _HOST_ROUTE_POOLS):
        if not any(pool.overlaps(net) for net in routed):
            break
    else:
        raise RuntimeError("no free address pool for host routes")
    usable = [h for h in range(1, pool.num_addresses - 1) if h & 0xFF not in (0, 255)]
    hosts = random.Random(f"{switch}:{pool}").sample(usable, min(count, len(usable)))
    return [f"{pool.network_address + h}/32" for h in sorted(hosts)]


def probe_victim_ip(intent: dict[str, Any]) -> str:
    """Return the cross-rack web IP used by the default Clos P4 fabric probe path."""
    from nika.net_env.clos.design import build_clos_fabric_model

    topo_size = intent.get("topo_size", "s")
    model = build_clos_fabric_model(topo_size)
    observer = model.client_endpoints()[0]
    victim = next(
        web for web in model.web_endpoints() if web.leaf_id != observer.leaf_id
    )
    return victim.ip


def lpm_prefix_for_dst(intent: dict[str, Any], switch: str, dst_ip: str) -> str | None:
    """Return the longest programmed LPM prefix on ``switch`` that covers ``dst_ip``."""
    addr = ipaddress.ip_address(dst_ip)
    entries = intent["switches"][switch].get("ipv4_lpm") or []
    best: str | None = None
    best_len = -1
    for entry in entries:
        network = ipaddress.ip_network(str(entry["prefix"]), strict=False)
        if addr in network and int(network.prefixlen) > best_len:
            best = str(entry["prefix"])
            best_len = int(network.prefixlen)
    return best


def wrong_local_group_id(
    intent: dict[str, Any], switch: str, prefix: str
) -> int | None:
    """Pick a local-host ActionSelector group that misroutes traffic off the rack."""
    entries = intent["switches"][switch].get("ipv4_lpm") or []
    for entry in entries:
        if str(entry["prefix"]) != prefix and entry.get("kind") == "local_host":
            return int(entry["group_id"])
    return other_group_id(intent, switch, prefix)


def fabric_table_entry_prefix(
    intent: dict[str, Any],
    switch: str,
    net_env: Any,
    dst_ip: str | None = None,
) -> str | None:
    """Resolve the LPM prefix for table-entry faults on supported P4 fabrics."""
    gw = (
        net_env.p4_gateway_capability()
        if hasattr(net_env, "p4_gateway_capability")
        else None
    )
    if gw is not None:
        return gw.table_entry_prefix(intent, switch, dst_ip)
    fab = (
        net_env.p4_fabric_capability()
        if hasattr(net_env, "p4_fabric_capability")
        else None
    )
    if fab is not None:
        return fab.table_entry_prefix(intent, switch, dst_ip)
    return lpm_prefix(intent, switch)


def fabric_misconfig_group_id(
    intent: dict[str, Any], switch: str, prefix: str, net_env: Any
) -> int | None:
    """Resolve a wrong ActionSelector group for table-entry misconfig faults."""
    fab = (
        net_env.p4_fabric_capability()
        if hasattr(net_env, "p4_fabric_capability")
        else None
    )
    if fab is not None:
        return fab.misconfig_group_id(intent, switch, prefix)
    return other_group_id(intent, switch, prefix)
