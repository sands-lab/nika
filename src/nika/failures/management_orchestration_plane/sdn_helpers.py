"""Shared ONOS controller state, southbound filter, OVS channel, and REST policy recovery helpers."""

from __future__ import annotations

import json
import re

from nika.failures.support.benchmark_targets import choice
from nika.failures.support.oracle import (
    OracleStep,
    all_of,
    contains,
    lacks,
    shell,
)
from nika.net_env.capabilities import SdnFabricCapability
from nika.service.lab.nft_api import (
    nft_chain_has_rule,
    nft_drop_chains,
    nft_list_chain_command,
)
from nika.utils.polling import wait_until

ONOS_OF_PORT_DEFAULT = 6653
ONOS_OF_PORT_MISMATCH = 6633
_DROP_TABLE = "filter"
_DISCONNECT_WAIT_SEC = 30.0

_DEVICES_UNAVAILABLE = all_of(
    contains(r'"available":\s*false', "ONOS lists switches as unavailable"),
    lacks(r'"available":\s*true', "no switch is available"),
)


def _benchmark_controller(ctx) -> dict[str, str]:
    """Benchmark target: one SDN controller (falls back to ``host0``)."""
    controller_pool = ctx.roles.get("controllers") or ctx.controllers
    return {"host_name": choice(ctx.rng, controller_pool, ctx.host0)}


def _southbound_drop_rule(port: int) -> str:
    return f"tcp dport {int(port)} drop"


def _southbound_drop_present(runtime, host: str, port: int) -> bool:
    """True when the controller drops ``port`` in every hooked filter chain."""
    rule = _southbound_drop_rule(port)
    return all(
        nft_chain_has_rule(
            runtime.exec(host, nft_list_chain_command(_DROP_TABLE, chain)), rule
        )
        for chain in nft_drop_chains("inet")
    )


def _tcp_listening(runtime, host: str, port: int) -> bool:
    """True when ``host`` has a TCP socket in LISTEN on ``port`` (any address)."""
    # /proc works on images without ss/netstat; state 0A is LISTEN.
    out = runtime.exec(
        host,
        f"awk 'NR>1 && $4==\"0A\" && $2 ~ /:{int(port):04X}$/' "
        "/proc/net/tcp /proc/net/tcp6 2>/dev/null | head -1",
    ).strip()
    return bool(out)


def _probe_switch(net_env) -> str:
    """Fabric switch whose controller channel the oracle inspects."""
    model = getattr(net_env, "model", None)
    leaves = list(getattr(model, "leaves", None) or [])
    return leaves[0] if leaves else "leaf_1"


def _switch_channel(
    switch: str, purpose: str, expect, *, evidence: bool = False
) -> OracleStep:
    """The switch's controller target and session state."""
    return shell(
        switch,
        "ovs-vsctl --columns=target,is_connected list controller",
        purpose,
        expect,
        evidence=evidence,
        attempts=6,
        interval_sec=10,
    )


def _disconnected(port: int):
    return all_of(
        contains(
            rf"tcp:[0-9.]+:{port}\b", f"the switch targets controller port {port}"
        ),
        contains(r"is_connected\s*:\s*false", "the switch has no controller session"),
    )


def _listeners(host: str, ports: str, purpose: str, expect, **kw) -> OracleStep:
    return shell(
        host,
        "if out=$(ss -ltn 2>&1); then "
        f"echo \"$out\" | grep -E ':({ports})\\b' || echo NO_LISTENER; "
        'else echo "ss failed: $out"; fi',
        purpose,
        expect,
        **kw,
    )


def _active_onos_apps(
    runtime, sdn: SdnFabricCapability, *, required: set[str] | None = None
) -> set[str]:
    raw = sdn.onos_get(runtime, "/onos/v1/applications")
    try:
        snapshot = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Cannot read the controller application state: {raw[:500]}"
        ) from exc
    if not isinstance(snapshot, dict) or not isinstance(
        snapshot.get("applications"), list
    ):
        raise RuntimeError(f"Cannot read the controller application state: {raw[:500]}")
    installed = {app["name"] for app in snapshot["applications"]}
    if required and not required.issubset(installed):
        raise RuntimeError(
            f"Controller application registry is missing {sorted(required - installed)}"
        )
    return {
        app["name"] for app in snapshot["applications"] if app.get("state") == "ACTIVE"
    }


def _restore_onos_apps(runtime, sdn: SdnFabricCapability, saved: set[str]) -> bool:
    current = set()
    last_error = None

    def ready():
        nonlocal current, last_error
        try:
            current = _active_onos_apps(runtime, sdn, required=saved)
        except RuntimeError as exc:
            last_error = str(exc)
            return False
        return True

    if not wait_until(ready, 120, interval_s=2):
        raise RuntimeError(
            f"Controller application state did not become ready: {last_error}"
        )
    operations: list[tuple[str, str, dict | None]] = [
        ("POST", f"/onos/v1/applications/{name}/active", None)
        for name in sorted(saved - current)
    ]
    operations += [
        ("DELETE", f"/onos/v1/applications/{name}/active", None)
        for name in sorted(current - saved)
    ]
    if operations:
        sdn.onos_batch_resilient(runtime, operations, operation="recover applications")
    return sdn.wait_for_onos(runtime, timeout_sec=120, stable_checks=2) and wait_until(
        lambda: _active_onos_apps(runtime, sdn, required=saved) == saved,
        60,
        interval_s=2,
    )


def _flow_policy(flow: dict) -> dict:
    return {
        key: flow[key]
        for key in (
            "deviceId",
            "tableId",
            "priority",
            "timeout",
            "isPermanent",
            "selector",
            "treatment",
        )
        if key in flow
    }


def _group_policy(group: dict) -> dict:
    raw_id = group.get("givenGroupId", group.get("groupId"))
    if raw_id is None:
        raw_id = group["id"]
    group_id = int(str(raw_id), 0)
    return {
        "type": group["type"],
        "appCookie": group["appCookie"],
        "groupId": str(group_id),
        "buckets": [
            {
                key: bucket[key]
                for key in ("weight", "treatment", "watchPort", "watchGroup")
                if key in bucket
            }
            for bucket in group["buckets"]
        ],
    }


def _datapath_id(runtime, switch: str) -> str:
    raw = runtime.exec(
        switch, f"ovs-vsctl get bridge {switch} other-config:datapath-id 2>/dev/null"
    )
    value = raw.strip().strip('"')
    if not re.fullmatch(r"[0-9a-fA-F]{16}", value):
        raise RuntimeError(f"{switch!r} has no configured datapath ID: {raw!r}")
    return value
