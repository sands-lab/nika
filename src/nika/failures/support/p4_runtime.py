"""Scenario-neutral helpers for P4Runtime forwarding failures and probes."""

from __future__ import annotations

import ipaddress
import json
import shlex
import time
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from nika.probes.results import build_verify_result
from nika.runtime.base import LabRuntime

BAD_PORT = 31


def run_manager(
    runtime: LabRuntime, *args: str, timeout: float = 90.0, **kwargs: str
) -> dict[str, Any]:
    """Run the shared P4Runtime manager against the live scenario intent."""
    from nika.net_env.utils.kathara.p4_fabric import run_manager as shared_run_manager

    return shared_run_manager(runtime, *args, timeout=timeout, **kwargs)


def read_switch(runtime: LabRuntime, switch: str) -> dict | None:
    """P4Runtime view of one switch from the controller, or ``None``."""
    try:
        payload = run_manager(runtime, "read", "--switch", switch, timeout=60)
        return payload["switches"][switch]
    except (RuntimeError, KeyError, TypeError):
        return None


def read_runtime_config_value(
    runtime: LabRuntime, switch: str, table: str, port: int
) -> int | None:
    """Read the live action parameter of ``table``'s entry for ``port`` via P4Runtime."""
    observed = read_switch(runtime, switch)
    if observed is None:
        return None
    for row in (observed.get("runtime_config") or {}).get(table) or []:
        if row.get("is_default") or int(row.get("key", -1)) != int(port):
            continue
        values = [v for k, v in row.items() if k.startswith("param_")]
        if values:
            return int(values[0])
    return None


def load_intent(runtime: LabRuntime) -> dict[str, Any]:
    """Read the intent installed by either supported P4 scenario."""
    from nika.net_env.utils.kathara.p4_fabric import load_intent as shared_load_intent

    return shared_load_intent(runtime)


def lpm_prefix(intent: dict[str, Any], switch: str) -> str | None:
    """Choose a routed prefix, preferring a multi-path group when present."""
    entries = intent["switches"][switch].get("ipv4_lpm") or []
    groups = {
        int(group["group_id"]): group
        for group in intent["switches"][switch].get("groups") or []
    }
    for entry in entries:
        group = groups.get(int(entry["group_id"]))
        if group and len(group.get("member_ids") or []) > 1:
            return str(entry["prefix"])
    return str(entries[0]["prefix"]) if entries else None


def other_group_id(intent: dict[str, Any], switch: str, prefix: str) -> int | None:
    """Choose a different programmed group for an LPM misconfiguration."""
    entries = intent["switches"][switch].get("ipv4_lpm") or []
    return next(
        (int(entry["group_id"]) for entry in entries if str(entry["prefix"]) != prefix),
        None,
    )


def ecmp_target(intent: dict[str, Any], switch: str) -> tuple[str, int, int, str]:
    """Return an LPM entry and one member from a multi-member selector group."""
    state = intent["switches"][switch]
    groups = state.get("groups") or []
    group = next(
        (item for item in groups if len(item.get("member_ids") or []) > 1), None
    )
    if group is None:
        raise RuntimeError(f"No ECMP group on {switch}")
    group_id = int(group["group_id"])
    prefix = next(
        str(entry["prefix"])
        for entry in state.get("ipv4_lpm") or []
        if int(entry["group_id"]) == group_id
    )
    member_id = int(group["member_ids"][0])
    peer = next(
        str(member["peer"])
        for member in state.get("members") or []
        if int(member["member_id"]) == member_id
    )
    return prefix, group_id, member_id, peer


def partial_write_routes(intent: dict[str, Any], switch: str) -> dict[str, Any]:
    """Pick the two routes whose selector groups the partial batch exchanges.

    One multi-path route (the faulted ECMP target) and the switch's first
    locally attached HTTP service route. Also returns a second local host to send
    from and an endpoint behind an untouched multi-path route as control.
    """
    state = intent["switches"][switch]
    endpoints = {str(e["name"]): str(e["ip"]) for e in intent["endpoints"]}
    peers = {int(m["member_id"]): str(m["peer"]) for m in state["members"]}
    groups = {
        int(g["group_id"]): [int(m) for m in g["member_ids"]] for g in state["groups"]
    }
    victim_prefix, victim_group, *_ = ecmp_target(intent, switch)
    local = [
        (str(e["prefix"]), int(e["group_id"]), peers[groups[int(e["group_id"])][0]])
        for e in state["ipv4_lpm"]
        if len(groups[int(e["group_id"])]) == 1
        and peers[groups[int(e["group_id"])][0]] in endpoints
    ]
    if len(local) < 2:
        raise RuntimeError(f"{switch} has fewer than two local host routes")
    services = {
        e["name"] for e in intent["endpoints"] if e["role"] in {"web", "http_service"}
    }
    host_prefix, host_group, host = next(row for row in local if row[2] in services)
    sender = next(name for _, _, name in local if name != host)

    def covered(prefix: str) -> str:
        net = ipaddress.ip_network(prefix)
        return next(n for n, ip in endpoints.items() if ipaddress.ip_address(ip) in net)

    control_prefix = next(
        str(e["prefix"])
        for e in state["ipv4_lpm"]
        if len(groups[int(e["group_id"])]) > 1 and str(e["prefix"]) != victim_prefix
    )
    victim, control = covered(victim_prefix), covered(control_prefix)
    return {
        "switch": switch,
        "victim_prefix": victim_prefix,
        "victim_group": int(victim_group),
        "victim_members": groups[int(victim_group)],
        "host_prefix": host_prefix,
        "host_group": host_group,
        "host_members": groups[host_group],
        "host": host,
        "host_ip": endpoints[host],
        "sender": sender,
        "victim": victim,
        "victim_ip": endpoints[victim],
        "control": control,
        "control_ip": endpoints[control],
    }


_STAGED_PIPELINE_STEM = "pipeline_candidate"


def lpm_capacity(intent: dict[str, Any]) -> int:
    """Return the pipeline LPM capacity exposed by the installed intent."""
    return int((intent.get("pipeline") or {}).get("ipv4_lpm_size") or 256)


def load_blackhole_pipeline(
    runtime: LabRuntime, switch: str, source: Path
) -> tuple[str, str]:
    """Compile a drop-all pipeline and stage it for the shared manager.

    Staging files use a neutral name and the switch-side build files are removed,
    so the lab filesystem does not name the fault. Call
    :func:`remove_staged_pipeline` after pushing the pipeline.
    """
    from nika.net_env.utils.kathara.p4_fabric import (
        FABRIC_DIR,
        compile_pipeline_on_switch,
        copy_from_switch,
        copy_into_switch,
    )

    stem = f"{_STAGED_PIPELINE_STEM}_{uuid.uuid4().hex}"
    p4info = f"{FABRIC_DIR}/{stem}.p4info.txt"
    json_path = f"{FABRIC_DIR}/{stem}.json"
    program = f"/tmp/{stem}.p4"
    with ExitStack() as rollback:
        try:
            copy_into_switch(runtime, switch, program, source.read_bytes())
            compile_pipeline_on_switch(
                runtime, switch, program, f"{stem}.p4info.txt", f"{stem}.json"
            )
            for dest in (json_path, p4info):
                data = copy_from_switch(runtime, switch, f"/tmp/{Path(dest).name}")
                rollback.callback(runtime.exec, "fabric_mgr", f"rm -f {dest}")
                copy_into_switch(runtime, "fabric_mgr", dest, data)
        finally:
            runtime.exec(
                switch,
                f"rm -f {program} /tmp/{stem}.p4i /tmp/{stem}.json /tmp/{stem}.p4info.txt",
            )
        # The caller now owns both manager files.
        rollback.pop_all()
    return p4info, json_path


def remove_staged_pipeline(runtime: LabRuntime, p4info: str, json_path: str) -> None:
    """Delete the manager-side staging copies once the pipeline is pushed."""
    runtime.exec("fabric_mgr", f"rm -f {p4info} {json_path}")


def capture_entity(runtime, switch, kind, field, value):
    """Capture one forwarding entity before its first mutation."""
    import copy

    result = run_manager(runtime, "read", "--switch", switch, timeout=60)
    state = (result.get("switches") or {}).get(switch) or {}
    row = next((r for r in state.get(kind, []) if r.get(field) == value), None)
    if row is None:
        raise RuntimeError(f"Cannot capture {kind} {value} on {switch}")
    return copy.deepcopy(row)


def restore_entities(failure, switch, entities):
    """Restore captured forwarding entities and compare their live fields."""
    from nika.net_env.utils.kathara.p4runtime_writes import p4runtime_write

    if not entities:
        return build_verify_result(
            failure,
            False,
            {"host": switch, "reason": "No forwarding snapshot was captured."},
        )

    kinds = {
        "member": ("members", "member_id"),
        "group": ("groups", "group_id"),
        "lpm": ("ipv4_lpm", "prefix"),
    }
    result = run_manager(failure.runtime, "read", "--switch", switch, timeout=60)
    state = (result.get("switches") or {}).get(switch) or {}
    updates = []
    for kind, original in entities:
        collection, key = kinds[kind]
        present = any(
            row.get(key) == original[key] for row in state.get(collection, [])
        )
        updates.append({"type": "MODIFY" if present else "INSERT", kind: original})
    written = p4runtime_write(failure.runtime, switch, updates) if updates else {}
    observed = run_manager(failure.runtime, "read", "--switch", switch, timeout=60)
    live = (observed.get("switches") or {}).get(switch) or {}
    ok = bool(entities) and bool(written.get("ok"))
    for kind, original in entities:
        collection, key = kinds[kind]
        row = next(
            (r for r in live.get(collection, []) if r.get(key) == original[key]), {}
        )
        ok = ok and all(row.get(field) == value for field, value in original.items())
    return build_verify_result(failure, ok, {"host": switch, "write": written})


def capture_switch(runtime, switch):
    """Capture the live switch state before a destructive dataplane failure."""
    import copy

    state = (
        run_manager(runtime, "read", "--switch", switch, timeout=60).get("switches")
        or {}
    ).get(switch)
    if not state or not state.get("pipeline"):
        raise RuntimeError(f"Cannot capture P4 switch {switch}")
    return copy.deepcopy(state)


def restore_switch(failure, switch, original):
    """Rebuild captured forwarding state with the installed pipeline and intent."""
    import copy

    from nika.net_env.utils.kathara.p4_fabric import (
        BMV2_QUEUE_DEPTH,
        INTENT_PATH,
        copy_into_switch,
    )
    from nika.net_env.utils.kathara.p4runtime_writes import p4runtime_write, require_ok

    if original is None:
        return build_verify_result(
            failure,
            False,
            {"host": switch, "reason": "No switch snapshot was captured."},
        )
    fields = ("members", "groups", "ipv4_lpm", "pipeline", "runtime_config")
    try:
        current = capture_switch(failure.runtime, switch)
    except RuntimeError:
        current = None
    if current is not None and all(
        current.get(key) == original.get(key) for key in fields
    ):
        return build_verify_result(failure, True, {"host": switch})
    intent = load_intent(failure.runtime)
    replay = copy.deepcopy(intent)
    for kind in ("members", "groups", "ipv4_lpm"):
        replay["switches"][switch][kind] = original[kind]
    try:
        copy_into_switch(
            failure.runtime, "fabric_mgr", INTENT_PATH, json.dumps(replay).encode()
        )
        require_ok(
            run_manager(failure.runtime, "apply", "--switch", switch, timeout=180),
            "P4 switch replay",
        )
        failure.runtime.exec(
            switch,
            f"printf 'set_queue_depth {BMV2_QUEUE_DEPTH}\\n' "
            "| simple_switch_CLI >/dev/null 2>&1 || true",
            timeout=15,
        )
    finally:
        copy_into_switch(
            failure.runtime,
            "fabric_mgr",
            INTENT_PATH,
            json.dumps(intent, indent=2).encode(),
        )
    observed = capture_switch(failure.runtime, switch)
    updates = []
    schemas = {
        "ecn_config": ("egress_port", "set_ecn_threshold", "threshold"),
        "int_mtu_config": ("egress_spec", "set_int_mtu", "mtu"),
        "egress_mtu": ("egress_spec", "set_egress_mtu", "mtu"),
    }
    for table, (field, action, param) in schemas.items():
        for row in (original.get("runtime_config") or {}).get(table, []):
            if not row.get("is_default"):
                updates.append(
                    {
                        "type": "MODIFY",
                        "table": table,
                        "match": {field: row["key"]},
                        "action": action,
                        "params": {param: row["param_1"]},
                    }
                )
    old_acl = (original.get("runtime_config") or {}).get("icmp_acl", [])
    live_acl = (observed.get("runtime_config") or {}).get("icmp_acl", [])
    old_keys = {tuple(row["keys"]) for row in old_acl if not row.get("is_default")}
    live_keys = {tuple(row["keys"]) for row in live_acl if not row.get("is_default")}
    for key in live_keys - old_keys:
        updates.append(
            {
                "type": "DELETE",
                "table": "icmp_acl",
                "match": {"type": key[0], "code": key[1]},
            }
        )
    for key in old_keys - live_keys:
        updates.append(
            {
                "table": "icmp_acl",
                "match": {"type": key[0], "code": key[1]},
                "action": "drop",
            }
        )
    if updates:
        require_ok(
            p4runtime_write(failure.runtime, switch, updates),
            "P4 runtime config replay",
        )
    observed = capture_switch(failure.runtime, switch)
    ok = all(observed.get(kind) == original.get(kind) for kind in fields)
    return build_verify_result(failure, ok, {"host": switch})


# TEST-NET-3 is outside the authored and filler address pools.
TABLE_PROBE_PREFIX = "203.0.113.77/32"
TABLE_FULL_MESSAGE = "Error when adding match entry to target"
TABLE_CAPACITY_PROBE = r"""
import ipaddress, json, sys
sys.path.insert(0, sys.argv[5])
import p4rt_manager as m
name, prefix, intent_path, p4info_path = sys.argv[1:5]
switch = m.load_json(intent_path)["switches"][name]
index = m.P4InfoIndex(m.load_p4info(p4info_path))
entry = {"prefix": prefix, "group_id": int(switch["ipv4_lpm"][0]["group_id"])}
client = None
out = {"prefix": prefix, "inserted": False, "codes": [], "messages": []}

def read_lpm_prefixes():
    prefixes = []
    for row in m.table_rows(client, index, m.TABLE_IPV4):
        dst = (row.get("match") or {}).get("dstAddr")
        if isinstance(dst, str):
            prefixes.append(dst)
        elif isinstance(dst, list) and len(dst) == 2:
            val = ipaddress.IPv4Address(dst[0])
            mask = ipaddress.IPv4Address(dst[1])
            try:
                prefixes.append(
                    str(ipaddress.IPv4Network(f"{val}/{mask}", strict=False))
                )
            except ValueError:
                prefixes.append(f"{val}&&&{mask}")
        else:
            prefixes.append(None)
    return prefixes

try:
    client = m.connect(switch)
    before = read_lpm_prefixes()
    out["occupancy"] = len(before)
    if prefix in before:
        raise RuntimeError("Diagnostic prefix already exists")
    try:
        statuses = m.write_updates(client, [m.lpm_entity(index, entry)])
        out["codes"] = [status["code"] for status in statuses]
        out["messages"] = [status["message"] for status in statuses]
        out["inserted"] = out["codes"] == ["OK"]
    finally:
        live = read_lpm_prefixes()
        if prefix in live:
            cleanup = m.write_updates(
                client, [m.lpm_entity(index, entry, kind="DELETE")]
            )
            if any(status["code"] != "OK" for status in cleanup):
                raise RuntimeError("Diagnostic route cleanup failed")
            after = read_lpm_prefixes()
            out["present_after"] = prefix in after
        else:
            out["present_after"] = False
except Exception as exc:
    out["error"] = str(exc)
finally:
    if client is not None:
        client.close()
print(json.dumps(out))
"""

_TRANSIENT_GRPC_CODES = {"DEADLINE_EXCEEDED", "UNAVAILABLE"}
_TRANSIENT_ERROR_TOKENS = (
    "deadline_exceeded",
    "deadline exceeded",
    "unavailable",
    "resource_exhausted",
    "aborted",
    "connection reset",
    "broken pipe",
    "timeout",
    "timed out",
)


def _is_transient_capacity_error(result: dict[str, Any]) -> bool:
    if set(result.get("codes") or []) & _TRANSIENT_GRPC_CODES:
        return True
    err = result.get("error")
    if isinstance(err, str):
        lower = err.lower()
        return any(token in lower for token in _TRANSIENT_ERROR_TOKENS)
    return False


def table_capacity_command(switch: str) -> str:
    """Build a diagnostic that attempts one route and removes it if installed."""
    from nika.net_env.utils.kathara.p4_fabric import (
        INTENT_PATH,
        MANAGER_DIR,
        P4INFO_PATH,
    )

    return (
        f"python3 -B -c {shlex.quote(TABLE_CAPACITY_PROBE)} {shlex.quote(switch)} "
        f"{TABLE_PROBE_PREFIX} {INTENT_PATH} {P4INFO_PATH} {MANAGER_DIR}"
    )


def probe_table_capacity(runtime: LabRuntime, switch: str) -> dict[str, Any]:
    """Try an unused route; report device status and verify diagnostic cleanup."""
    cmd = table_capacity_command(switch)
    result: dict[str, Any] = {}
    for attempt in range(2):
        try:
            output = runtime.exec("fabric_mgr", cmd, timeout=60)
            result = json.loads(output.strip().splitlines()[-1])
        except (RuntimeError, ValueError, IndexError) as exc:
            result = {"error": str(exc)}
        if attempt == 0 and _is_transient_capacity_error(result):
            time.sleep(1.0)
            continue
        return result
    return result


def table_capacity_rejected(result: dict[str, Any]) -> bool:
    """Accept resource errors, including BMv2's specific target-full response."""
    codes = set(result.get("codes") or [])
    messages = result.get("messages") or []
    return (
        "error" not in result
        and result.get("inserted") is False
        and result.get("present_after") is False
        and (
            codes == {"RESOURCE_EXHAUSTED"}
            or codes == {"UNKNOWN"}
            and TABLE_FULL_MESSAGE in messages
        )
    )
