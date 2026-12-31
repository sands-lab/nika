#!/usr/bin/env python3
"""P4Runtime fabric manager (runs inside fabric_mgr).

``apply`` pushes the pipeline and the forwarding intent to every switch and
records each Write it sends, with the per-update status, in ``LOG_PATH``.
``read``, ``read-table`` and ``counters`` query the live P4Runtime state.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import p4.config.v1.p4info_pb2 as p4info_pb2
    import p4.v1.p4runtime_pb2 as p4runtime_pb2

if __package__:
    from .p4rt_client import (
        ACTION_FWD,
        COUNTER_EGRESS,
        COUNTER_INGRESS,
        ELECTION_LOW,
        LOG_PATH,
        PROFILE,
        TABLE_IPV4,
        P4InfoIndex,
        SwitchClient,
        _log,
        _now,
        _short,
        build_update,
        connect,
        controller_write,
        decode_mac,
        decode_prefix,
        decode_u,
        describe_update,
        encode_ipv4,
        encode_mac,
        encode_u,
        group_entity,
        load_json,
        load_p4info,
        lpm_entity,
        member_entity,
        table_entity,
        write_updates,
    )
else:
    from p4rt_client import (  # type: ignore[import-not-found]
        ACTION_FWD,
        COUNTER_EGRESS,
        COUNTER_INGRESS,
        ELECTION_LOW,
        LOG_PATH,
        PROFILE,
        TABLE_IPV4,
        P4InfoIndex,
        SwitchClient,
        _log,
        _now,
        _short,
        build_update,
        connect,
        controller_write,
        decode_mac,
        decode_prefix,
        decode_u,
        describe_update,
        encode_ipv4,
        encode_mac,
        encode_u,
        group_entity,
        load_json,
        load_p4info,
        lpm_entity,
        member_entity,
        table_entity,
        write_updates,
    )

__all__ = [
    "ACTION_FWD",
    "COUNTER_EGRESS",
    "COUNTER_INGRESS",
    "ELECTION_LOW",
    "LOG_PATH",
    "PROFILE",
    "TABLE_IPV4",
    "P4InfoIndex",
    "SwitchClient",
    "apply_switch",
    "build_parser",
    "build_update",
    "cmd_apply",
    "cmd_counters",
    "cmd_delete_lpm",
    "cmd_read",
    "cmd_read_table",
    "connect",
    "controller_write",
    "decode_mac",
    "decode_prefix",
    "decode_u",
    "describe_update",
    "encode_ipv4",
    "encode_mac",
    "encode_u",
    "group_entity",
    "intent_vs_observed",
    "load_json",
    "load_p4info",
    "lpm_entity",
    "main",
    "member_entity",
    "observed_switch",
    "read_counters",
    "switch_summary",
    "table_entity",
    "table_rows",
    "write_updates",
]


def _runtime_updates(
    index: P4InfoIndex, switch: dict
) -> Iterator[p4runtime_pb2.Update]:
    yield table_entity(
        index,
        "runtime_role",
        action="set_role",
        params={"role": switch["role_id"]},
        default=True,
        kind="MODIFY",
    )
    for raw_port, threshold in switch.get("ecn", {}).items():
        port = int(raw_port)
        yield table_entity(
            index,
            "ecn_config",
            match={"egress_port": port},
            action="set_ecn_threshold",
            params={"threshold": int(threshold)},
        )
        yield table_entity(
            index,
            "int_mtu_config",
            match={"egress_spec": port},
            action="set_int_mtu",
            params={"mtu": int(switch["int"]["mtu"])},
        )
    for raw_port, mtu in (switch.get("egress_mtu") or {}).items():
        yield table_entity(
            index,
            "egress_mtu",
            match={"egress_spec": int(raw_port)},
            action="set_egress_mtu",
            params={"mtu": int(mtu)},
        )
    if "int_node" in index.tables:
        yield table_entity(
            index,
            "int_node",
            action="set_int_node",
            params={"node_id": int(switch["device_id"])},
            default=True,
            kind="MODIFY",
        )
    if switch.get("role") == "gateway":
        yield from _gateway_updates(index, switch)


def _gateway_updates(
    index: P4InfoIndex, switch: dict
) -> Iterator[p4runtime_pb2.Update]:
    source = switch["int"]
    yield table_entity(
        index,
        "int_watchlist",
        match={"dstAddr": "10.0.0.0/8"},
        action="int_source",
        params={
            "hop_ml": int(source["hop_ml"]),
            "remaining_hop_cnt": int(source["remaining_hop_cnt"]),
            "instructions": int(source["instructions"]),
        },
    )
    # Edge ICMP hardening: drop timestamp and address-mask requests
    # (RFC 6918 deprecates the latter).
    for icmp_type in (13, 17):
        yield table_entity(
            index,
            "icmp_acl",
            match={"type": icmp_type, "code": 0},
            action="drop",
        )
    lb = switch.get("l4_load_balancer") or {}
    if not lb:
        return
    vip = lb["vip"]
    yield table_entity(
        index,
        "lb_vip",
        match={
            "dstAddr": vip["ip"],
            "dstPort": int(vip["port"]),
            "protocol": 6,
        },
        action="set_lb_vip",
        params={"version": int(lb["pool_version"])},
    )
    backends = lb["backends"]
    for bucket in range(int(lb["hash"]["buckets"])):
        yield table_entity(
            index,
            "lb_pool",
            match={
                "lbPoolVersion": int(lb["pool_version"]),
                "lbBucket": bucket,
            },
            action="set_pool_dip",
            params={"dip": backends[bucket % len(backends)]["dip"]},
        )


def apply_switch(
    client: SwitchClient,
    index: P4InfoIndex,
    switch: dict[str, Any],
    p4info: p4info_pb2.P4Info,
    device_config: bytes,
) -> None:
    import p4.v1.p4runtime_pb2 as p4runtime_pb2

    name = str(switch.get("name") or switch["address"])
    client.set_pipeline(p4info, device_config)
    _log(
        [
            f"{_now()} SetForwardingPipelineConfig device={name} "
            f"device_id={client.device_id} action=VERIFY_AND_COMMIT: OK"
        ]
    )
    updates = [member_entity(index, m) for m in switch["members"]]
    for session in switch.get("clone_sessions", []):
        update = p4runtime_pb2.Update(type=p4runtime_pb2.Update.INSERT)
        clone = update.entity.packet_replication_engine_entry.clone_session_entry
        clone.session_id = session["session_id"]
        clone.replicas.add(egress_port=session["port"], instance=1)
        updates.append(update)
    updates.extend(group_entity(index, g) for g in switch["groups"])
    updates.extend(lpm_entity(index, e) for e in switch["ipv4_lpm"])
    failed = [
        status
        for status in controller_write(client, index, name, updates)
        if status["code"] != "OK"
    ]
    if failed:
        raise RuntimeError(f"failed to write forwarding state on {name}: {failed}")
    if "role_id" not in switch:
        return
    runtime_updates = list(_runtime_updates(index, switch))
    failed = [
        (describe_update(index, update), status)
        for update, status in zip(
            runtime_updates,
            controller_write(client, index, name, runtime_updates),
            strict=True,
        )
        if status["code"] != "OK"
    ]
    if failed:
        raise RuntimeError(f"failed to write runtime configuration on {name}: {failed}")


def read_counters(client: SwitchClient, index: P4InfoIndex) -> dict[str, dict]:
    """Return non-zero P4Runtime counters, without the rest of switch state."""
    import p4.v1.p4runtime_pb2 as p4runtime_pb2

    counters: dict[str, dict] = {
        "ingress": {},
        "egress": {},
        "flow_syn": {},
        "flow_non_syn": {},
    }
    for name, bucket in (
        (COUNTER_INGRESS, "ingress"),
        (COUNTER_EGRESS, "egress"),
        ("flow_syn_total", "flow_syn"),
        ("flow_non_syn_total", "flow_non_syn"),
    ):
        if name not in index.counters:
            continue
        cent = p4runtime_pb2.Entity()
        cent.counter_entry.counter_id = index.counter_id(name)
        for entity in client.read_entities(cent):
            if entity.HasField("counter_entry"):
                entry = entity.counter_entry
                packets = int(entry.data.packet_count)
                bytes_ = int(entry.data.byte_count)
                if packets or bytes_:
                    counters[bucket][int(entry.index.index)] = {
                        "packets": packets,
                        "bytes": bytes_,
                    }
    return counters


def _table_prefix(item: p4runtime_pb2.TableEntry) -> str | None:
    prefix = None
    for mf in item.match:
        if mf.HasField("lpm"):
            prefix = decode_prefix(mf.lpm.value, mf.lpm.prefix_len)
        elif mf.HasField("ternary"):
            value = str(ipaddress.IPv4Address(mf.ternary.value.rjust(4, b"\0")))
            mask = str(ipaddress.IPv4Address(mf.ternary.mask.rjust(4, b"\0")))
            try:
                prefix = str(ipaddress.IPv4Network(f"{value}/{mask}", strict=False))
            except ValueError:
                prefix = f"{value}&&&{mask}"
    return prefix


def _read_runtime_config(
    client: SwitchClient, index: P4InfoIndex
) -> dict[str, list[dict[str, int | list[int]]]]:
    import p4.v1.p4runtime_pb2 as p4runtime_pb2

    runtime_config = {}
    for table_name in (
        "ecn_config",
        "int_mtu_config",
        "egress_mtu",
        "runtime_role",
        "icmp_acl",
    ):
        if table_name not in index.tables:
            continue
        request = p4runtime_pb2.Entity()
        request.table_entry.table_id = index.table_id(table_name)
        values = []
        for entity in client.read_entities(request):
            if not entity.HasField("table_entry"):
                continue
            entry = entity.table_entry
            row: dict[str, int | list[int]] = {
                "key": decode_u(entry.match[0].exact.value) if entry.match else 0,
                "keys": [decode_u(m.exact.value) for m in entry.match],
                "is_default": int(entry.is_default_action),
            }
            if entry.action.HasField("action"):
                for param in entry.action.action.params:
                    row[f"param_{param.param_id}"] = decode_u(param.value)
            values.append(row)
        runtime_config[table_name] = values

    return runtime_config


def observed_switch(client: SwitchClient, index: P4InfoIndex) -> dict[str, Any]:
    import p4.v1.p4runtime_pb2 as p4runtime_pb2

    pipeline = client.get_pipeline()
    # The programs carry no @pkginfo name, so compare the loaded P4Info tables
    # with the P4Info this manager programs.
    loaded = set(pipeline.pop("tables", None) or [])
    missing = sorted({t.preamble.name for t in index.p4info.tables} - loaded)
    pipeline.pop("table_count", None)
    pipeline["missing_tables"] = missing
    pipeline["matches_intent"] = bool(pipeline.get("ok")) and not missing
    members = []
    groups = []
    ipv4_lpm = []
    counters = read_counters(client, index)
    registers: dict[str, Any] = {}

    wildcard = p4runtime_pb2.Entity()
    wildcard.action_profile_member.action_profile_id = index.profile_id(PROFILE)
    group_w = p4runtime_pb2.Entity()
    group_w.action_profile_group.action_profile_id = index.profile_id(PROFILE)
    table_w = p4runtime_pb2.Entity()
    table_w.table_entry.table_id = index.table_id(TABLE_IPV4)
    for entity in client.read_entities(wildcard, group_w, table_w):
        if entity.HasField("action_profile_member"):
            item = entity.action_profile_member
            params = {p.param_id: p.value for p in item.action.params}
            src_id = index.action_param(ACTION_FWD, "srcAddr").id
            dst_id = index.action_param(ACTION_FWD, "dstAddr").id
            port_id = index.action_param(ACTION_FWD, "port").id
            members.append(
                {
                    "member_id": int(item.member_id),
                    "src_mac": decode_mac(params.get(src_id, b"")),
                    "dst_mac": decode_mac(params.get(dst_id, b"")),
                    "port": decode_u(params.get(port_id, b"")),
                }
            )
        elif entity.HasField("action_profile_group"):
            item = entity.action_profile_group
            groups.append(
                {
                    "group_id": int(item.group_id),
                    "member_ids": [int(m.member_id) for m in item.members],
                }
            )
        elif entity.HasField("table_entry"):
            item = entity.table_entry
            prefix = _table_prefix(item)
            ipv4_lpm.append(
                {
                    "prefix": prefix,
                    "group_id": int(item.action.action_profile_group_id),
                }
            )

    for name in ("queue_occupancy",):
        if name not in index.registers:
            continue
        request = p4runtime_pb2.Entity()
        request.register_entry.register_id = index.register_id(name)
        values = {}
        for entity in client.read_entities(request):
            if entity.HasField("register_entry"):
                entry = entity.register_entry
                values[int(entry.index.index)] = decode_u(entry.data.bitstring)
        registers[name] = values

    runtime_config = _read_runtime_config(client, index)
    return {
        "pipeline": pipeline,
        "members": sorted(members, key=lambda m: m["member_id"]),
        "groups": sorted(groups, key=lambda g: g["group_id"]),
        "ipv4_lpm": sorted(ipv4_lpm, key=lambda e: e["prefix"] or ""),
        "counters": counters,
        "registers": registers,
        "runtime_config": runtime_config,
        "arbitration": {"master": True, "election_id": ELECTION_LOW},
    }


def intent_vs_observed(switch: dict[str, Any], observed: dict[str, Any]) -> list[str]:
    mismatches: list[str] = []
    want_groups = {
        int(g["group_id"]): sorted(int(m) for m in g["member_ids"])
        for g in switch["groups"]
    }
    got_groups = {
        int(g["group_id"]): sorted(int(m) for m in g["member_ids"])
        for g in observed.get("groups", [])
    }
    if want_groups != got_groups:
        mismatches.append("groups")
    want_lpm = {e["prefix"]: int(e["group_id"]) for e in switch["ipv4_lpm"]}
    got_lpm = {
        e["prefix"]: int(e["group_id"])
        for e in observed.get("ipv4_lpm", [])
        if e.get("prefix")
    }
    if want_lpm != got_lpm:
        mismatches.append("ipv4_lpm")
    want_members = {
        int(m["member_id"]): (
            m["src_mac"].lower(),
            m["dst_mac"].lower(),
            int(m["port"]),
        )
        for m in switch["members"]
    }
    got_members = {
        int(m["member_id"]): (
            str(m.get("src_mac", "")).lower(),
            str(m.get("dst_mac", "")).lower(),
            int(m.get("port") or 0),
        )
        for m in observed.get("members", [])
    }
    if want_members != got_members:
        mismatches.append("members")
    return mismatches


def switch_summary(observed: dict[str, Any], mismatches: list[str]) -> dict[str, Any]:
    """Compact per-switch digest printed ahead of the full read output."""
    pipeline = observed.get("pipeline") or {}
    return {
        "pipeline_ok": bool(pipeline.get("ok")),
        "pipeline_matches_intent": bool(pipeline.get("matches_intent")),
        "members": len(observed.get("members") or []),
        "groups": len(observed.get("groups") or []),
        "ipv4_lpm": len(observed.get("ipv4_lpm") or []),
        "mismatches": mismatches,
        "nonzero_counter_ports": {
            kind: len(ports) for kind, ports in observed["counters"].items()
        },
    }


def cmd_apply(args: argparse.Namespace) -> None:
    intent = load_json(args.intent)
    p4info = load_p4info(args.p4info)
    index = P4InfoIndex(p4info)
    with open(args.json, "rb") as handle:
        device_config = handle.read()
    names = [args.switch] if args.switch else list(intent["switches"])
    results = {}
    for name in names:
        switch = intent["switches"][name]
        client = connect(switch)
        try:
            apply_switch(client, index, switch, p4info, device_config)
            observed = observed_switch(client, index)
            mismatches = intent_vs_observed(switch, observed)
            results[name] = {
                "ok": not mismatches,
                "mismatches": mismatches,
                "pipeline": observed.get("pipeline"),
                "ipv4_lpm_count": len(observed.get("ipv4_lpm") or []),
                "member_count": len(observed.get("members") or []),
                "group_count": len(observed.get("groups") or []),
            }
        finally:
            client.close()
    ok = all(row["ok"] for row in results.values())
    print(json.dumps({"ok": ok, "switches": results}))
    if not ok:
        raise SystemExit(2)


def cmd_read(args: argparse.Namespace) -> None:
    intent = load_json(args.intent)
    p4info = load_p4info(args.p4info)
    index = P4InfoIndex(p4info)
    names = args.switches or (
        [args.switch] if args.switch else list(intent["switches"])
    )
    payload = {}
    summary = {}
    for name in names:
        switch = intent["switches"][name]
        client = connect(switch)
        try:
            observed = observed_switch(client, index)
            payload[name] = observed
            payload[name]["mismatches"] = intent_vs_observed(switch, observed)
            summary[name] = switch_summary(observed, payload[name]["mismatches"])
        finally:
            client.close()
    # Summary first: tool output is head/tail truncated, so it must lead.
    print(
        json.dumps({"ok": True, "summary": summary, "switches": payload}, default=str)
    )


def table_rows(
    client: SwitchClient, index: P4InfoIndex, table_name: str
) -> list[dict[str, Any]]:
    """Read every entry of one table with decoded keys, action and params."""
    import p4.v1.p4runtime_pb2 as p4runtime_pb2

    table = index.tables[table_name]
    fields = {int(f.id): _short(f.name) for f in table.match_fields}
    actions = {int(a.preamble.id): a for a in index.p4info.actions}
    request = p4runtime_pb2.Entity()
    request.table_entry.table_id = index.table_id(table_name)
    rows = []
    for entity in client.read_entities(request):
        if not entity.HasField("table_entry"):
            continue
        entry = entity.table_entry
        match: dict[str, Any] = {}
        for mf in entry.match:
            name = fields.get(int(mf.field_id), str(mf.field_id))
            if mf.HasField("exact"):
                match[name] = decode_u(mf.exact.value)
            elif mf.HasField("lpm"):
                match[name] = decode_prefix(mf.lpm.value, mf.lpm.prefix_len)
            elif mf.HasField("ternary"):
                match[name] = [
                    decode_u(mf.ternary.value),
                    decode_u(mf.ternary.mask),
                ]
        action = actions.get(int(entry.action.action.action_id))
        names = {int(p.id): p.name for p in action.params} if action else {}
        rows.append(
            {
                "match": match,
                "priority": int(entry.priority),
                "group_id": int(entry.action.action_profile_group_id),
                "action": _short(action.preamble.name) if action else None,
                "params": {
                    names.get(int(p.param_id), str(p.param_id)): decode_u(p.value)
                    for p in entry.action.action.params
                },
            }
        )
    return rows


def cmd_read_table(args: argparse.Namespace) -> None:
    """Dump every entry of one table, keyed by the table name."""
    intent = load_json(args.intent)
    index = P4InfoIndex(load_p4info(args.p4info))
    if args.table not in index.tables:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"unknown table {args.table}",
                    "tables": sorted(index.tables),
                }
            )
        )
        return
    client = connect(intent["switches"][args.switch])
    try:
        rows = table_rows(client, index, args.table)
    finally:
        client.close()
    print(json.dumps({"ok": True, "switch": args.switch, "tables": {args.table: rows}}))


def cmd_counters(args: argparse.Namespace) -> None:
    intent = load_json(args.intent)
    p4info = load_p4info(args.p4info)
    index = P4InfoIndex(p4info)
    names = [args.switch] if args.switch else list(intent["switches"])
    payload = {}
    summary = {}
    for name in names:
        client = connect(intent["switches"][name])
        try:
            observed = observed_switch(client, index)
            payload[name] = observed["counters"]
            summary[name] = {
                kind: {
                    "ports": len(ports),
                    "packets": sum(c["packets"] for c in ports.values()),
                }
                for kind, ports in observed["counters"].items()
            }
        finally:
            client.close()
    print(json.dumps({"ok": True, "summary": summary, "counters": payload}))


def cmd_delete_lpm(args: argparse.Namespace) -> None:
    intent = load_json(args.intent)
    index = P4InfoIndex(load_p4info(args.p4info))
    switch = intent["switches"][args.switch]
    client = connect(switch)
    try:
        statuses = controller_write(
            client,
            index,
            args.switch,
            [lpm_entity(index, {"prefix": args.prefix}, kind="DELETE")],
        )
    finally:
        client.close()
    print(
        json.dumps(
            {"ok": all(s["code"] == "OK" for s in statuses), "statuses": statuses}
        )
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="P4Runtime fabric manager", fromfile_prefix_chars="@"
    )
    parser.add_argument("--intent", default="/tmp/p4_fabric/intent.json")
    parser.add_argument("--p4info", default="/tmp/p4_fabric/fabric.p4info.txt")
    parser.add_argument("--json", default="/tmp/p4_fabric/fabric.json")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_apply = sub.add_parser("apply")
    p_apply.add_argument("--switch")
    p_apply.set_defaults(func=cmd_apply)

    p_delete = sub.add_parser("delete-lpm")
    p_delete.add_argument("--switch", required=True)
    p_delete.add_argument("--prefix", required=True)
    p_delete.set_defaults(func=cmd_delete_lpm)

    p_read = sub.add_parser("read")
    selection = p_read.add_mutually_exclusive_group()
    selection.add_argument("--switch")
    selection.add_argument("--switches", nargs="+")
    p_read.set_defaults(func=cmd_read)

    p_table = sub.add_parser("read-table")
    p_table.add_argument("--switch", required=True)
    p_table.add_argument("--table", required=True)
    p_table.set_defaults(func=cmd_read_table)

    p_ctr = sub.add_parser("counters")
    p_ctr.add_argument("--switch")
    p_ctr.set_defaults(func=cmd_counters)
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
