"""Review RouterOS IS-IS identity from accepted configs and raw neighbor tables."""

import re
from hashlib import sha256

from nika.net_env.utils.routeros.common import routeros_interface

from . import metrics, run


def isis_lines(config, section):
    selected = False
    for line in config.replace("\\\n", " ").splitlines():
        line = line.strip()
        if line.startswith("/"):
            words = line[1:].split()
            if words:
                words = words[0].split("/") + words[1:]
            selected = words[:3] == ["routing", "isis", section]
        if selected and not line.startswith(("#", ";")):
            yield line


def candidate_system_ids(configs):
    ids = {}
    for node, config in configs.items():
        candidates = set()
        for line in isis_lines(config, "instance"):
            match = re.search(
                r'\bsystem-id\s*=\s*"?((?:[a-fA-F0-9]{4}\.){2}[a-fA-F0-9]{4})"?(?=\s|$)',
                line,
            )
            if match:
                candidates.add(match[1].casefold())
        if len(candidates) == 1:
            ids[node] = candidates.pop()
    return ids if len(ids) == len(configs) == len(set(ids.values())) else {}


def l2_only_ptp_ports(config):
    templates = {}
    for line in isis_lines(config, "interface-template"):
        words = line.split()
        attrs = dict(re.findall(r"([\w-]+)=([^\s]+)", line))
        if "interfaces" in attrs:
            for port in attrs["interfaces"].strip('"').split(","):
                templates.setdefault(port, set()).add(
                    attrs.get("levels") == "l2"
                    and "ptp" in words
                    and "passive" not in words
                )
    return {port for port, flags in templates.items() if flags == {True}}


def up_neighbors(raw, allowed_without_level=()):
    pairs = set()
    for line in raw.splitlines():
        fields = dict(re.findall(r"([\w-]+)=([^\s]+)", line))
        level = fields.get("level-type", fields.get("level"))
        if (
            fields.get("state") == "up"
            and (
                level in {"l2", "2"}
                or (level is None and fields.get("interface") in allowed_without_level)
            )
            and "srcid" in fields
            and "interface" in fields
        ):
            pairs.add((fields["srcid"].casefold(), fields["interface"]))
    return pairs


def exact_peer(observed, peer, port):
    return {system for system, interface in observed if interface == port} == {peer}


def review(directory, result, spec, configs):
    """Return a separate result for the public peer-and-port requirement."""
    raw_statuses = result["predicate_statuses"]
    statuses = raw_statuses.copy()
    ids = candidate_system_ids(configs) if result["L1"] == "passed" else {}
    configured_l2_ptp = {
        node: l2_only_ptp_ports(config) for node, config in configs.items()
    }
    bindings = {}
    if result["L1"] == "passed":
        for label, contract in metrics.scopes(spec):
            raw = {
                r["intent"]: r
                for r in metrics.rows(directory / f"runtime-{label}.json")
            }
            neighbors = {}
            intents = [i for i in contract.intents if i.adjacency]
            for intent in intents:
                adjacency = intent.adjacency
                row = raw.get(intent.id, {})
                evidence = row.get("evidence", {})
                if "output" in evidence and row["status"] in {"passed", "failed"}:
                    neighbors[adjacency.local_node] = up_neighbors(
                        evidence["output"],
                        configured_l2_ptp.get(adjacency.local_node, ()),
                    )
            for intent in intents:
                adjacency = intent.adjacency
                local, peer = adjacency.local_node, adjacency.remote_node
                key = f"{label}/{intent.id}"
                port = routeros_interface(adjacency.local_interface)
                peer_port = routeros_interface(adjacency.remote_interface)
                if not ids or local not in neighbors or peer not in neighbors:
                    statuses[key] = "unverified"
                    continue
                matched = exact_peer(neighbors[local], ids[peer], port) and exact_peer(
                    neighbors[peer], ids[local], peer_port
                )
                statuses[key] = "passed" if matched else "failed"
                bindings[key] = {
                    "local_node": local,
                    "port": port,
                    "peer_node": peer,
                    "peer_port": peer_port,
                    "peer_system_id": ids[peer],
                    "configured_l2_only_ptp": port in configured_l2_ptp.get(local, ()),
                    "raw_up_l2_neighbors": sorted(neighbors[local]),
                    "raw_up_l2_reverse_neighbors": sorted(neighbors[peer]),
                    "released_status": raw_statuses[key],
                    "public_behavior_status": statuses[key],
                }
    counts = metrics.counts(statuses.values())
    behavior = {
        "source_result_sha256": sha256(
            (directory / "result.json").read_bytes()
        ).hexdigest(),
        "round": result["round"],
        "released": {
            key: result[key]
            for key in ("L1", "L2", "L3", "batfish", "intent_passed", "intent_total")
        },
        "public_behavior": {
            "L1": result["L1"],
            "L2": result["L2"],
            "L3": "passed"
            if counts["pct"] == 100
            else (
                "unverified"
                if "unverified" in statuses.values()
                else result["L3"]
                if result["L1"] != "passed"
                else "failed"
            ),
            **{f"intent_{key}": value for key, value in counts.items()},
        },
        "predicate_statuses": statuses,
        "bindings": bindings,
    }
    run.write_json(directory / "behavior.json", behavior)
    return behavior


def feedback_failures(feedback, behavior):
    """Keep only failures that survive the independent identity review."""
    statuses = behavior["predicate_statuses"]
    feedback["intent_failures"] = [
        row
        for row in feedback["intent_failures"]
        if statuses.get(f"{row['state']}/{row['expected']['id']}") != "passed"
    ]
    return feedback
