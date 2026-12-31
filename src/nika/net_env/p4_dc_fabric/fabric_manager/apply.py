"""Compile the P4 pipeline once and program every BMv2 switch over P4Runtime."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from nika.net_env.p4_dc_fabric.fabric_manager.intent import build_forwarding_intent
from nika.net_env.p4_dc_fabric.topology_model import ClosFabricModel
from nika.net_env.utils.kathara.p4_fabric import (
    FABRIC_DIR,
    INTENT_PATH,
    JSON_PATH,
    P4INFO_PATH,
    compile_pipeline,
    configure_switch_queues,
    copy_into_switch,
    run_manager,
    switch_exec,
    wait_for_switch_grpc,
)
from nika.runtime.base import LabRuntime
from nika.utils.logger import system_logger

logger = system_logger

PIPELINE_SOURCE = Path(__file__).resolve().parents[1] / "fabric.p4"


def reconcile_fabric(
    runtime: LabRuntime,
    model: ClosFabricModel,
    *,
    wait_grpc_sec: float = 180.0,
) -> dict[str, Any]:
    """Compile once, push pipeline + forwarding intent, confirm Read matches."""
    wait_for_switch_grpc(runtime, model, wait_grpc_sec)
    switch_exec(runtime, "fabric_mgr", f"mkdir -p {FABRIC_DIR}", timeout=10)

    p4info, device_json = compile_pipeline(
        runtime, model.leaves[0], PIPELINE_SOURCE, "fabric"
    )
    copy_into_switch(runtime, "fabric_mgr", P4INFO_PATH, p4info)
    copy_into_switch(runtime, "fabric_mgr", JSON_PATH, device_json)

    intent = build_forwarding_intent(model)
    copy_into_switch(
        runtime,
        "fabric_mgr",
        INTENT_PATH,
        json.dumps(intent, indent=2).encode(),
    )

    result = run_manager(runtime, "apply", timeout=180)
    if not result.get("ok"):
        raise RuntimeError(f"P4Runtime apply failed: {result}")
    configure_switch_queues(runtime, model)

    observed = run_manager(runtime, "read", timeout=120)
    logger.info(
        "Programmed P4 fabric %s: %s switches",
        model.topo_size,
        len(intent["switches"]),
    )
    return {"intent": intent, "apply": result, "observed": observed}
