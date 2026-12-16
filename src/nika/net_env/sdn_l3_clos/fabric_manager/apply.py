"""Apply and reconcile L3 Clos forwarding via ONOS (live OF sessions)."""

from __future__ import annotations

import base64
import json
import shlex
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from nika.probes.collection import VerifyCollection

from nika.net_env.sdn_l3_clos.fabric_manager.forwarding_rules import (
    build_forwarding_rules,
)
from nika.net_env.sdn_l3_clos.fabric_manager.openflow import (
    _is_bare_output_port_token as _is_bare_output_port_token,
)
from nika.net_env.sdn_l3_clos.fabric_manager.openflow import (
    _is_skippable_unsupported_flow as _is_skippable_unsupported_flow,
)
from nika.net_env.sdn_l3_clos.fabric_manager.openflow import (
    _parse_actions as _parse_actions,
)
from nika.net_env.sdn_l3_clos.fabric_manager.openflow import (
    _parse_match as _parse_match,
)
from nika.net_env.sdn_l3_clos.fabric_manager.openflow import (
    _resolve_ofport as _resolve_ofport,
)
from nika.net_env.sdn_l3_clos.topology_model import (
    ONOS_OF_PORT,
    ONOS_OOB_IP,
    ONOS_REST_PORT,
    ClosFabricModel,
    dpid_for_leaf,
    dpid_for_spine,
)
from nika.runtime.base import LabRuntime
from nika.utils.logger import system_logger
from nika.utils.parallel import bounded_parallel_map

logger = system_logger

_ONOS_AUTH = "onos:rocks"
_REST_APP = "org.onosproject.rest"
_TRANSIENT_ONOS_ERROR_MARKERS = (
    "connection refused",
    "errno 111",
    "timed out",
    "timeout",
    "temporary failure",
    "connection reset",
    "remote end closed",
    "network is unreachable",
)


_OF_CONTROLLER_COMPONENT = (
    "org.onosproject.openflow.controller.impl.OpenFlowControllerImpl"
)


def _exec(
    runtime: LabRuntime | VerifyCollection, host: str, cmd: str, timeout: float = 60.0
) -> str:
    return runtime.exec(host, cmd, timeout=timeout)


def _onos_url(path: str) -> str:
    return f"http://{ONOS_OOB_IP}:{ONOS_REST_PORT}{path}"


def onos_get_command(path: str) -> str:
    return f"curl -s -u {_ONOS_AUTH} --connect-timeout 3 '{_onos_url(path)}' || echo '{{}}'"


def onos_get(
    runtime: LabRuntime | VerifyCollection, path: str, *, timeout: float = 30.0
) -> str:
    return _exec(
        runtime,
        "fabric_mgr",
        onos_get_command(path),
        timeout=timeout,
    )


def onos_json(runtime: LabRuntime | VerifyCollection, path: str) -> Any:
    raw = onos_get(runtime, path)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


def _onos_request(
    runtime: LabRuntime,
    method: str,
    path: str,
    data: dict[str, Any] | None = None,
    *,
    timeout: float = 60.0,
) -> str:
    if data is None:
        return _exec(
            runtime,
            "fabric_mgr",
            f"curl -s -u {_ONOS_AUTH} -X {method} '{_onos_url(path)}' || true",
            timeout=timeout,
        )
    payload = base64.b64encode(json.dumps(data).encode()).decode()
    cmd = (
        f"rm -f /tmp/onos_body.json; echo {payload} | base64 -d | "
        f"curl -s -u {_ONOS_AUTH} -H 'Content-Type: application/json' "
        f"-X {method} '{_onos_url(path)}' --data-binary @- || true"
    )
    return _exec(runtime, "fabric_mgr", cmd, timeout=timeout)


def _is_transient_onos_failure(response: dict[str, Any]) -> bool:
    """True when ONOS REST was unreachable or briefly overloaded."""
    status = response.get("status")
    if isinstance(status, int) and status in {502, 503, 504}:
        return True
    error = str(response.get("error") or "").lower()
    return any(marker in error for marker in _TRANSIENT_ONOS_ERROR_MARKERS)


def wait_for_onos(
    runtime: LabRuntime,
    *,
    timeout_sec: float = 180.0,
    stable_checks: int = 3,
) -> bool:
    """Wait until ONOS REST answers stably (avoids one-shot false positives)."""
    deadline = time.time() + timeout_sec
    consecutive = 0
    while time.time() < deadline:
        out = onos_get(runtime, "/onos/v1/devices")
        if "devices" in out and "FAIL" not in out:
            consecutive += 1
            if consecutive >= stable_checks:
                return True
        else:
            consecutive = 0
        time.sleep(3)
    return False


def _onos_jvm_alive(runtime: LabRuntime) -> bool:
    """True when the ONOS/Karaf JVM is still running inside the onos node."""
    # Bracket the first letter so pgrep does not match this shell argv
    # (same pattern as sdn_controller_crash inject/verify).
    out = _exec(
        runtime,
        "onos",
        "pgrep -af '[o]rg.apache.karaf.main.Main|[a]pache-karaf' "
        "2>/dev/null "
        "| grep -v 'pgrep\\|bash\\|grep\\|onos-entrypoint\\|sleep infinity' "
        "| grep -v '<defunct>' "
        "| grep . || true",
        timeout=15.0,
    )
    return bool(out.strip())


def _start_onos_service(runtime: LabRuntime) -> None:
    """Start ONOS if the JVM is gone (entrypoint does not auto-restart)."""
    # Bracket patterns avoid pgrep matching this command string. Use setsid so
    # the restarted Karaf survives the Kathara/docker exec session ending.
    _exec(
        runtime,
        "onos",
        "cd /root/onos && "
        "(pgrep -f '[o]rg.apache.karaf.main.Main' >/dev/null 2>&1 || "
        "setsid /root/onos/bin/onos-service server "
        ">/tmp/onos-service.log 2>&1 < /dev/null &)",
        timeout=15.0,
    )


def _recover_onos_rest(
    runtime: LabRuntime,
    *,
    timeout_sec: float = 180.0,
    stable_checks: int = 2,
    wait_before_restart_sec: float | None = None,
) -> bool:
    """Wait for ONOS REST; restart the JVM only if it is clearly dead.

    ``onos-entrypoint.sh`` keeps PID 1 alive after ONOS exits so
    ``sdn_controller_crash`` can leave the controller down. Fabric deploy and
    group/flow install must recover themselves when the JVM dies under load
    (see #54 Connection refused / REST unavailable while retrying).

    Do not restart while the JVM is still booting: a short REST wait followed
    by a false-negative process check would start a second Karaf and destabilize
    the lab.
    """
    initial_wait = (
        timeout_sec if wait_before_restart_sec is None else wait_before_restart_sec
    )
    if wait_for_onos(runtime, timeout_sec=initial_wait, stable_checks=stable_checks):
        return True
    if _onos_jvm_alive(runtime):
        # JVM is up (or still starting) but REST did not answer in time.
        if (
            wait_before_restart_sec is not None
            and wait_before_restart_sec < timeout_sec
        ):
            return wait_for_onos(
                runtime, timeout_sec=timeout_sec, stable_checks=stable_checks
            )
        return False
    logger.warning("ONOS JVM is down; restarting onos-service for fabric apply")
    _start_onos_service(runtime)
    if not wait_for_onos(runtime, timeout_sec=timeout_sec, stable_checks=stable_checks):
        return False
    activate_onos_apps(runtime)
    # App activate can briefly bounce Jetty.
    return wait_for_onos(runtime, timeout_sec=120.0, stable_checks=stable_checks)


def activate_onos_apps(runtime: LabRuntime) -> None:
    """Keep discovery + FlowRule/Group providers; disable reactive L2 fwd."""
    for app in (
        "org.onosproject.drivers",
        "org.onosproject.openflow-base",
        "org.onosproject.openflow",
        "org.onosproject.lldpprovider",
        "org.onosproject.hostprovider",
    ):
        _onos_request(runtime, "POST", f"/onos/v1/applications/{app}/active")
    for app in (
        "org.onosproject.fwd",
        "org.onosproject.reactive",
    ):
        _onos_request(runtime, "DELETE", f"/onos/v1/applications/{app}/active")


def get_openflow_listen_ports(runtime: LabRuntime) -> list[int] | None:
    """Return ONOS ``openflowPorts`` from live component config (None if unknown)."""
    config = onos_json(runtime, f"/onos/v1/configuration/{_OF_CONTROLLER_COMPONENT}")
    props = config.get(_OF_CONTROLLER_COMPONENT, config) if config else {}
    value = props.get("openflowPorts") if isinstance(props, dict) else None
    if isinstance(value, dict):
        value = value.get("value")
    if value is None:
        return None
    return [int(p) for p in str(value).replace(" ", "").split(",") if p.isdigit()]


def set_openflow_listen_ports(runtime: LabRuntime, ports: list[int]) -> str:
    """Set ONOS ``openflowPorts``; ONOS restarts its OpenFlow listeners."""
    return _onos_request(
        runtime,
        "POST",
        f"/onos/v1/configuration/{_OF_CONTROLLER_COMPONENT}",
        {"openflowPorts": ",".join(str(int(p)) for p in ports)},
    )


def onos_topology_snapshot(runtime: LabRuntime | VerifyCollection) -> dict[str, Any]:
    return {
        "devices": onos_json(runtime, "/onos/v1/devices"),
        "links": onos_json(runtime, "/onos/v1/links"),
        "hosts": onos_json(runtime, "/onos/v1/hosts"),
    }


def onos_flow_snapshot(runtime: LabRuntime) -> dict[str, Any]:
    return onos_json(runtime, "/onos/v1/flows")


def onos_group_snapshot(runtime: LabRuntime) -> dict[str, Any]:
    return onos_json(runtime, "/onos/v1/groups")


def wait_for_of_sessions(
    runtime: LabRuntime, model: ClosFabricModel, *, timeout_sec: float = 180.0
) -> bool:
    expected = set(model.expected_device_ids())
    min_links = max(1, model.expected_leaf_spine_link_count() // 2)
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        snap = onos_topology_snapshot(runtime)
        devices = snap.get("devices", {}).get("devices", [])
        available = {
            d.get("id")
            for d in devices
            if d.get("available") and d.get("id") in expected
        }
        link_count = len(snap.get("links", {}).get("links", []))
        if available == expected and link_count >= min_links:
            return True
        time.sleep(3)
    return False


def ensure_controllers_attached(runtime: LabRuntime, model: ClosFabricModel) -> None:
    def attach(switch: str) -> None:
        _exec(
            runtime,
            switch,
            f"ovs-vsctl set-controller {switch} "
            f"tcp:{ONOS_OOB_IP}:{ONOS_OF_PORT} || true",
        )

    bounded_parallel_map(attach, list(model.leaves + model.spines))


def _set_dpid(runtime: LabRuntime, switch: str, dpid_hex: str) -> None:
    _exec(
        runtime,
        switch,
        f"ovs-vsctl set bridge {switch} other-config:datapath-id={dpid_hex}",
    )


def _switch_dpids(model: ClosFabricModel) -> list[tuple[str, str]]:
    leaves = [
        (leaf, dpid_for_leaf(leaf_id))
        for leaf_id, leaf in enumerate(model.leaves, start=1)
    ]
    spines = [
        (spine, dpid_for_spine(spine_id))
        for spine_id, spine in enumerate(model.spines, start=1)
    ]
    return leaves + spines


def _ofport_map(
    runtime: LabRuntime, switch: str, model: ClosFabricModel
) -> dict[str, str]:
    wanted = {port.name for port in model.ports.get(switch, [])}
    if not wanted:
        return {}
    raw = _exec(
        runtime,
        switch,
        "ovs-vsctl -f csv --no-heading --columns=name,ofport "
        "list Interface 2>/dev/null || true",
    )
    mapping: dict[str, str] = {}
    for line in raw.splitlines():
        name, sep, ofport = line.partition(",")
        if not sep:
            continue
        name = name.strip().strip('"')
        ofport = ofport.strip().strip('"')
        if name in wanted and ofport.lstrip("-").isdigit() and int(ofport) > 0:
            mapping[name] = ofport
    return mapping


# Cap ops per Kathara-exec sub-batch so a large Clos (size l ≈ 240 groups)
# does not hammer Jetty in one tight loop. Payload cap still avoids ARG_MAX.
_ONOS_BATCH_MAX_OPS = 16
_ONOS_BATCH_MAX_PAYLOAD_BYTES = 48_000
_ONOS_BATCH_PAUSE_SEC = 0.25


def _onos_batch(
    runtime: LabRuntime,
    ops: list[tuple[str, str, dict[str, Any] | None]],
    *,
    timeout: float = 300.0,
) -> str:
    """Run many ONOS REST calls inside fabric_mgr (one Kathara exec)."""
    # Kathara passes the command through a shell in the target container.  A
    # large Clos can exceed execve's argument limit when all REST payloads are
    # encoded into one command line.  Keep each batch comfortably below it.
    script = r"""
import base64, json, urllib.request, sys
auth = base64.b64encode(b"onos:rocks").decode()
ops = json.loads(base64.b64decode(sys.argv[1]))
base = sys.argv[2]
out = []
transport_down = None
for method, path, body in ops:
    if transport_down is not None:
        out.append({"path": path, "error": transport_down[0], "status": transport_down[1]})
        continue
    url = base + path
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Basic " + auth)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            out.append({"path": path, "status": resp.status})
    except Exception as exc:  # noqa: BLE001
        code = getattr(getattr(exc, "code", None), "real", None) or getattr(exc, "code", None)
        err = str(exc)
        out.append({"path": path, "error": err, "status": code})
        low = err.lower()
        if any(
            m in low
            for m in (
                "connection refused",
                "errno 111",
                "timed out",
                "timeout",
                "connection reset",
                "remote end closed",
                "network is unreachable",
            )
        ) or code in (502, 503, 504):
            # Stop hammering a down/restarting controller; pad remaining ops
            # so the caller can retry only the unfinished set.
            transport_down = (err, code)
print(json.dumps(out))
"""

    def run(batch: list[tuple[str, str, dict[str, Any] | None]]) -> str:
        payload = base64.b64encode(json.dumps(batch).encode()).decode()
        cmd = f"python3 -c {shlex.quote(script)} {payload} '{_onos_url('')}'"
        return _exec(runtime, "fabric_mgr", cmd, timeout=timeout)

    batches: list[list[tuple[str, str, dict[str, Any] | None]]] = []
    batch: list[tuple[str, str, dict[str, Any] | None]] = []
    for operation in ops:
        candidate = [*batch, operation]
        over_payload = (
            batch
            and len(base64.b64encode(json.dumps(candidate).encode()))
            > _ONOS_BATCH_MAX_PAYLOAD_BYTES
        )
        over_count = len(candidate) > _ONOS_BATCH_MAX_OPS
        if batch and (over_payload or over_count):
            batches.append(batch)
            batch = [operation]
        else:
            batch = candidate
    if batch:
        batches.append(batch)

    responses: list[Any] = []
    for index, batch in enumerate(batches):
        if index > 0:
            time.sleep(_ONOS_BATCH_PAUSE_SEC)
        result = run(batch)
        try:
            responses.extend(json.loads(result))
        except json.JSONDecodeError:
            return result
    return json.dumps(responses)


def _require_onos_batch_success(result: str, *, operation: str) -> None:
    """Reject partial ONOS REST batches instead of hiding an update failure."""
    try:
        responses = json.loads(result)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"ONOS {operation} returned invalid JSON: {result[:500]}"
        ) from exc
    failures = [
        response
        for response in responses
        if not isinstance(response.get("status"), int)
        or not 200 <= response["status"] < 300
    ]
    if failures:
        raise RuntimeError(f"ONOS {operation} failed: {failures}")


def onos_batch_resilient(
    runtime: LabRuntime,
    ops: list[tuple[str, str, dict[str, Any] | None]],
    *,
    operation: str,
    retries: int = 5,
) -> str:
    """Run ONOS REST ops, retrying only transport / overload failures.

    Matches reported #54 failures such as::

        ONOS group install failed: [{'path': '...', 'error':
        '<urlopen error [Errno 111] Connection refused>', 'status': None}]

    Invalid JSON or mismatched batch shapes are not retried: ``_onos_batch``
    may already have applied earlier sub-batches, and re-POSTing/DELETEing
    those ops would create duplicate state or hard 404 failures.
    """
    if not ops:
        return "[]"
    pending = list(ops)
    last_result = "[]"
    for attempt in range(retries):
        if attempt > 0:
            logger.warning(
                "Retrying ONOS %s (%s op(s) left) after transient REST failure",
                operation,
                len(pending),
            )
            if not _recover_onos_rest(
                runtime,
                timeout_sec=120.0,
                stable_checks=2,
                wait_before_restart_sec=30.0,
            ):
                raise RuntimeError(f"ONOS REST unavailable while retrying {operation}")
            time.sleep(min(2 * attempt, 10))
        result = _onos_batch(runtime, pending)
        last_result = result
        try:
            responses = json.loads(result)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"ONOS {operation} returned invalid JSON: {result[:500]}"
            ) from exc
        if not isinstance(responses, list) or len(responses) != len(pending):
            raise RuntimeError(
                f"ONOS {operation} returned unexpected batch shape: {result[:500]}"
            )
        next_pending: list[tuple[str, str, dict[str, Any] | None]] = []
        hard_failures: list[Any] = []
        for op, response in zip(pending, responses, strict=True):
            if not isinstance(response, dict):
                hard_failures.append(response)
                continue
            method = op[0]
            status = response.get("status")
            if isinstance(status, int) and 200 <= status < 300:
                continue
            # Idempotent: clear/reinstall may DELETE resources already gone.
            if method == "DELETE" and status == 404:
                continue
            if _is_transient_onos_failure(response):
                next_pending.append(op)
            else:
                hard_failures.append(response)
        if hard_failures:
            raise RuntimeError(f"ONOS {operation} failed: {hard_failures}")
        pending = next_pending
        if not pending:
            return result
    _require_onos_batch_success(last_result, operation=operation)
    return last_result


def _bucket_ids_for_output_port(
    runtime: LabRuntime, device_id: str, cookie: str, output_port: str
) -> list[str]:
    groups = onos_json(runtime, f"/onos/v1/groups/{device_id}/{cookie}").get(
        "groups", []
    )
    return [
        str(bucket["bucketId"])
        for group in groups
        for bucket in group.get("buckets", [])
        if any(
            instruction.get("type") == "OUTPUT"
            and str(instruction.get("port")) == output_port
            for instruction in bucket.get("treatment", {}).get("instructions", [])
        )
    ]


def _wait_for_group_bucket_removal(
    runtime: LabRuntime,
    expected: set[tuple[str, str, str]],
    *,
    timeout_sec: float = 30.0,
) -> bool:
    """Wait until each failed-link bucket is absent and its group is ADDED."""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        ready = True
        for device_id, cookie, output_port in expected:
            payload = onos_json(runtime, f"/onos/v1/groups/{device_id}/{cookie}")
            groups = payload.get("groups", [])
            if len(groups) != 1 or groups[0].get("state") != "ADDED":
                ready = False
                break
            if _bucket_ids_for_output_port(runtime, device_id, cookie, output_port):
                ready = False
                break
        if ready:
            return True
        time.sleep(0.5)
    return False


def _group_app_cookie(group_id: int) -> str:
    # ONOS appCookie must be a hex token (0x...).
    return f"0x4e100000{int(group_id) & 0xFFFF:04x}"


def _wait_for_rest_resources_absent(
    runtime: LabRuntime, device_ids: list[str], *, timeout_sec: float = 30.0
) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        resources_remain = False
        for device_id in device_ids:
            flows = onos_json(runtime, f"/onos/v1/flows/{device_id}").get("flows", [])
            groups = onos_json(runtime, f"/onos/v1/groups/{device_id}").get(
                "groups", []
            )
            if any(flow.get("appId") == _REST_APP for flow in flows) or any(
                group.get("appId") == _REST_APP for group in groups
            ):
                resources_remain = True
                break
        if not resources_remain:
            return True
        time.sleep(0.5)
    return False


def _clear_rest_flows_groups(runtime: LabRuntime, device_ids: list[str]) -> None:
    ops: list[tuple[str, str, dict[str, Any] | None]] = []
    for device_id in device_ids:
        for flow in onos_json(runtime, f"/onos/v1/flows/{device_id}").get("flows", []):
            if flow.get("appId") != _REST_APP:
                continue
            fid = flow.get("id")
            if fid is None:
                continue
            ops.append(("DELETE", f"/onos/v1/flows/{device_id}/{fid}", None))
        for group in onos_json(runtime, f"/onos/v1/groups/{device_id}").get(
            "groups", []
        ):
            cookie = group.get("appCookie")
            if not cookie:
                continue
            ops.append(("DELETE", f"/onos/v1/groups/{device_id}/{cookie}", None))
    if ops:
        onos_batch_resilient(runtime, ops, operation="fabric clear")
        if not _wait_for_rest_resources_absent(runtime, device_ids):
            raise RuntimeError(
                "ONOS REST flows/groups did not disappear before reinstall"
            )


def _install_onos_group_body(
    group: dict[str, Any], port_map: dict[str, str]
) -> dict[str, Any]:
    buckets = []
    for bucket in group["buckets"]:
        instructions = _parse_actions(bucket["actions"], port_map)
        if instructions is None:
            raise ValueError(f"unsupported group bucket actions: {bucket['actions']}")
        buckets.append({"weight": 1, "treatment": {"instructions": instructions}})
    return {
        "type": "SELECT",
        "appCookie": _group_app_cookie(int(group["group_id"])),
        "groupId": str(group["group_id"]),
        "buckets": buckets,
    }


def install_onos_flow_body(
    flow: dict[str, Any], port_map: dict[str, str]
) -> dict[str, Any] | None:
    criteria = _parse_match(flow["match"], port_map)
    instructions = _parse_actions(flow["actions"], port_map)
    if criteria is None or instructions is None:
        return None
    return {
        "priority": int(flow.get("priority", 1000)),
        "timeout": 0,
        "isPermanent": True,
        "deviceId": flow["device_id"],
        "treatment": {"instructions": instructions},
        "selector": {"criteria": criteria},
    }


def _fabric_programmed(runtime: LabRuntime, model: ClosFabricModel) -> bool:
    if not model.leaves:
        return False
    state = observed_switch_state(runtime, model.leaves[0])
    return "group_id=" in state.get("groups", "") and (
        "nw_dst=" in state.get("flows", "") or "ip,nw_dst" in state.get("flows", "")
    )


def _controllers_attached(runtime: LabRuntime, model: ClosFabricModel) -> bool:
    if not model.leaves:
        return False
    ctrl = _exec(
        runtime,
        model.leaves[0],
        f"ovs-vsctl get-controller {model.leaves[0]} 2>/dev/null || true",
    )
    return ONOS_OOB_IP in ctrl and str(ONOS_OF_PORT) in ctrl


def apply_forwarding(runtime: LabRuntime, model: ClosFabricModel) -> dict[str, Any]:
    """Install proactive L3+ECMP rules through ONOS while OF sessions stay up."""
    rules = build_forwarding_rules(model)

    def prepare(item: tuple[str, str]) -> tuple[str, dict[str, str]]:
        switch, dpid_hex = item
        _set_dpid(runtime, switch, dpid_hex)
        return switch, _ofport_map(runtime, switch, model)

    port_maps = dict(bounded_parallel_map(prepare, _switch_dpids(model)))

    device_ids = sorted(
        {
            *(f["device_id"] for f in rules["flows"]),
            *(g["device_id"] for g in rules["groups"]),
        }
    )
    _clear_rest_flows_groups(runtime, device_ids)

    group_ops: list[tuple[str, str, dict[str, Any] | None]] = []
    for group in rules["groups"]:
        try:
            body = _install_onos_group_body(group, port_maps[group["switch"]])
            group_ops.append(("POST", f"/onos/v1/groups/{group['device_id']}", body))
        except Exception as exc:
            raise RuntimeError(
                f"ONOS group build failed on {group.get('switch')}: {exc}"
            ) from exc
    if group_ops:
        result = onos_batch_resilient(runtime, group_ops, operation="group install")
        logger.info("ONOS group install batch: %s", result[:500])

    deadline = time.time() + 90
    expected_groups = len(group_ops)
    while time.time() < deadline:
        groups = onos_group_snapshot(runtime).get("groups", [])
        rest_groups = [g for g in groups if g.get("appId") == _REST_APP]
        pending = [g for g in rest_groups if g.get("state") not in ("ADDED",)]
        added = [g for g in rest_groups if g.get("state") == "ADDED"]
        if expected_groups == 0:
            break
        if len(added) >= expected_groups and not pending:
            break
        time.sleep(1)
    else:
        logger.warning("some ONOS groups still pending before flow install")

    flow_ops: list[tuple[str, str, dict[str, Any] | None]] = []
    skipped = 0
    for flow in rules["flows"]:
        try:
            body = install_onos_flow_body(flow, port_maps[flow["switch"]])
            if body is None:
                if _is_skippable_unsupported_flow(flow):
                    skipped += 1
                    continue
                raise RuntimeError(
                    "required flow could not be translated on "
                    f"{flow.get('switch')}: match={flow.get('match')!r} "
                    f"actions={flow.get('actions')!r}"
                )
            flow_ops.append(("POST", f"/onos/v1/flows/{flow['device_id']}", body))
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError(
                f"ONOS flow build failed on {flow.get('switch')}: {exc}"
            ) from exc
    if flow_ops:
        result = onos_batch_resilient(runtime, flow_ops, operation="flow install")
        logger.info("ONOS flow install batch: %s", result[:500])
    if skipped:
        logger.info(
            "skipped %s Nicira/unsupported flows (static GW ARP covers hosts)",
            skipped,
        )

    return rules


def reconcile_fabric(
    runtime: LabRuntime,
    model: ClosFabricModel,
    *,
    wait_onos: bool = True,
) -> dict[str, Any]:
    """Discover topology on live ONOS, program forwarding, keep OF attached."""
    if _fabric_programmed(runtime, model) and _controllers_attached(runtime, model):
        return build_forwarding_rules(model)

    if wait_onos:
        if not _recover_onos_rest(runtime):
            raise RuntimeError("ONOS REST not ready within timeout before fabric apply")
        activate_onos_apps(runtime)
        # App activate/deactivate can briefly bounce Jetty; wait again.
        if not _recover_onos_rest(runtime, timeout_sec=120.0, stable_checks=2):
            raise RuntimeError("ONOS REST not ready after activating apps")
        ensure_controllers_attached(runtime, model)
        if not wait_for_of_sessions(runtime, model, timeout_sec=180):
            logger.warning("ONOS OF discovery incomplete; applying rules anyway")
    else:
        ensure_controllers_attached(runtime, model)

    return apply_forwarding(runtime, model)


def prune_groups_for_down_link(
    runtime: LabRuntime,
    model: ClosFabricModel,
    *,
    leaf: str,
    spine: str,
) -> dict[str, Any]:
    """Drop ECMP buckets that would use a down leaf–spine link (both directions)."""
    from nika.net_env.sdn_l3_clos.topology_model import rack_prefix

    rules = build_forwarding_rules(model)
    failed_prefix = rack_prefix(model.leaf_id(leaf))
    port_maps = dict(
        bounded_parallel_map(
            lambda switch: (switch, _ofport_map(runtime, switch, model)),
            list(model.leaves + model.spines),
        )
    )
    delete_ops: list[tuple[str, str, dict[str, Any] | None]] = []
    expected: set[tuple[str, str, str]] = set()
    for group in rules["groups"]:
        if group["switch"] != leaf and group.get("prefix") != failed_prefix:
            continue
        retained_buckets = [
            bucket for bucket in group["buckets"] if bucket.get("spine") != spine
        ]
        if not retained_buckets:
            continue
        group["buckets"] = retained_buckets
        device_id = group["device_id"]
        cookie = _group_app_cookie(int(group["group_id"]))
        port = model.port_to_peer(group["switch"], spine)
        if port is None:
            raise ValueError(f"No link from {group['switch']} to {spine}")
        failed_port = port_maps[group["switch"]][port.name]
        bucket_ids = _bucket_ids_for_output_port(
            runtime, device_id, cookie, failed_port
        )
        if not bucket_ids:
            raise RuntimeError(
                f"ONOS group {device_id}/{cookie} has no bucket for port {failed_port}"
            )
        expected.add((device_id, cookie, failed_port))
        bucket_path = ",".join(bucket_ids)
        delete_ops.append(
            (
                "DELETE",
                f"/onos/v1/groups/{device_id}/{cookie}/buckets/{bucket_path}",
                None,
            )
        )
    if delete_ops:
        onos_batch_resilient(runtime, delete_ops, operation="group bucket delete")
        if not _wait_for_group_bucket_removal(runtime, expected):
            raise RuntimeError("ONOS groups did not remove the failed-link buckets")
    return rules


def switch_observation_commands(switch: str) -> dict[str, str]:
    return {
        kind: f"ovs-ofctl -O OpenFlow13 dump-{kind} {switch} 2>/dev/null || true"
        for kind in ("flows", "groups", "ports")
    }


def observed_switch_state(
    runtime: LabRuntime | VerifyCollection, switch: str
) -> dict[str, str]:
    return {
        kind: _exec(runtime, switch, command)
        for kind, command in switch_observation_commands(switch).items()
    }


__all__ = [
    "ONOS_OF_PORT",
    "activate_onos_apps",
    "apply_forwarding",
    "ensure_controllers_attached",
    "onos_flow_snapshot",
    "onos_group_snapshot",
    "onos_topology_snapshot",
    "observed_switch_state",
    "prune_groups_for_down_link",
    "reconcile_fabric",
    "wait_for_of_sessions",
    "wait_for_onos",
]
