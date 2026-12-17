"""Fabric manager package for p4_dc_fabric."""

from nika.net_env.p4_dc_fabric.fabric_manager.apply import reconcile_fabric
from nika.net_env.p4_dc_fabric.fabric_manager.intent import (
    build_forwarding_intent,
    remote_rack_prefix,
)
from nika.net_env.utils.kathara.p4_fabric import (
    compile_pipeline_on_switch,
    load_intent,
    run_manager,
)

__all__ = [
    "build_forwarding_intent",
    "compile_pipeline_on_switch",
    "load_intent",
    "reconcile_fabric",
    "remote_rack_prefix",
    "run_manager",
]
