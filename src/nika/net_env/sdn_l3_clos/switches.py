"""Shared SDN / ONOS helpers used by failures and symptom probes."""

from __future__ import annotations

import base64
import json

from nika.net_env.sdn_l3_clos.topology_model import (
    device_id,
    dpid_for_leaf,
    dpid_for_spine,
)
from nika.net_env.utils.kathara.onos import ONOS_OOB_IP, ONOS_REST_PORT


def device_id_for_switch(switch: str) -> str:
    if switch.startswith("leaf_"):
        return device_id(dpid_for_leaf(int(switch.split("_", 1)[1])))
    if switch.startswith("spine_"):
        return device_id(dpid_for_spine(int(switch.split("_", 1)[1])))
    raise ValueError(f"unsupported SDN switch name: {switch}")


def onos_post_flow(runtime, device: str, body: dict) -> None:
    payload = base64.b64encode(json.dumps(body).encode()).decode()
    url = f"http://{ONOS_OOB_IP}:{ONOS_REST_PORT}/onos/v1/flows/{device}"
    runtime.exec(
        "fabric_mgr",
        f"echo {payload} | base64 -d | "
        f"curl -s -u onos:rocks -H 'Content-Type: application/json' "
        f"-X POST '{url}' --data-binary @- >/dev/null || true",
        timeout=30,
    )


def switch_controller_state(runtime, net_env) -> dict[str, dict[str, str]]:
    """Return each OVS bridge's controller target and is_connected flag."""
    model = getattr(net_env, "model", None)
    switches = list(getattr(model, "leaves", []) or []) + list(
        getattr(model, "spines", []) or []
    )
    state: dict[str, dict[str, str]] = {}
    for switch in switches:
        raw = runtime.exec(
            switch,
            "ovs-vsctl --format=csv --no-headings --columns=target,is_connected "
            "list controller 2>/dev/null || true",
        ).strip()
        target, _, connected = (
            raw.splitlines()[0].rpartition(",") if raw else ("", "", "")
        )
        state[switch] = {
            "target": target.strip().strip('"'),
            "is_connected": connected.strip(),
        }
    return state
