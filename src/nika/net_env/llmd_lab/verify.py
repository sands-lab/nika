"""Startup verification signals for the llmd_lab scenario."""

from __future__ import annotations

from typing import Any

from nika.net_env.llmd_lab.topology import LLMDTopology
from nika.net_env.utils.k8s_client_hosts import models_http_url, sync_llmd_client_hosts
from nika.net_env.verify import (
    build_lab_verify_result,
    k8s_namespace_phase_active,
    k8s_ready_node_count,
    k8s_unready_pods,
)
from nika.probes.collection import (
    VerifyCollection,
    VerifyCommand,
    collect_verify_commands,
    http_command,
    mesh_ping_command,
    ping_command,
)
from nika.probes.exec import exec_or_empty, host_has_ipv4, nodes_deployed
from nika.probes.network import http_ok, ping_ok, ping_unreachable
from nika.runtime.base import LabRuntime

# Namespaces whose pods carry the serving path: MetalLB (gateway VIP), the
# agentgateway data plane, and the llm-d router and model servers.
_SERVING_NAMESPACES = ("metallb-system", "agentgateway-system", "llm-d")


def _unready_serving_pods(
    runtime: LabRuntime | VerifyCollection,
) -> dict[str, list[str] | None]:
    """Return unready pods per serving namespace (``None``: no pods listed)."""
    result = {}
    for namespace in _SERVING_NAMESPACES:
        unready = k8s_unready_pods(
            exec_or_empty(
                runtime,
                "controller",
                f"kubectl get pods -n {namespace} --no-headers",
                timeout=60,
            )
        )
        if unready is None or unready:
            result[namespace] = unready
    return result


def _verify_llmd_lab(
    runtime: LabRuntime, *, scenario_name: str, full: bool, topo_size: str
) -> dict[str, Any]:
    """Fast readiness for inject: nodes/MetalLB plus llm-d gateway HTTP.

    Workload-scoped faults (e.g. NetworkPolicy deny in ``llm-d``) inject right
    after ``start_net_env`` returns, so startup must wait for the llm-d
    namespace and models path — not only for Ready k3s nodes.
    """
    topology = LLMDTopology(topo_size)
    addresses = topology.addresses
    commands = [
        VerifyCommand("controller", command, 10 if command.startswith("ip ") else 60)
        for command in (
            "kubectl get nodes --no-headers",
            "kubectl get ns llm-d -o jsonpath={.status.phase}",
            "kubectl get gateway -n llm-d llm-d-gateway -o jsonpath={.status.addresses[0].value}",
            "kubectl get pods -n metallb-system --no-headers",
            "ip -4 -o addr show dev eth0",
        )
    ]
    if full:
        commands.extend(
            VerifyCommand(
                "controller", f"kubectl get pods -n {namespace} --no-headers", 60
            )
            for namespace in _SERVING_NAMESPACES
        )
    collected = collect_verify_commands(runtime, commands)
    nodes = exec_or_empty(
        collected, "controller", "kubectl get nodes --no-headers", timeout=60
    )
    ready_nodes = k8s_ready_node_count(nodes)
    ns_phase = exec_or_empty(
        collected,
        "controller",
        "kubectl get ns llm-d -o jsonpath={.status.phase}",
        timeout=60,
    )
    gateway_addr = exec_or_empty(
        collected,
        "controller",
        "kubectl get gateway -n llm-d llm-d-gateway "
        "-o jsonpath={.status.addresses[0].value}",
        timeout=60,
    ).strip()
    sync_llmd_client_hosts(runtime, gateway_addr=gateway_addr)
    models_url = models_http_url(gateway_addr)
    commands = [
        VerifyCommand("client", ping_command(addresses["controller"], count=3), 15),
        VerifyCommand("client", http_command(models_url)),
    ]
    if full:
        commands.append(VerifyCommand("client", "ip -4 -o addr show dev eth0", 10))
        commands.extend(
            VerifyCommand("client", mesh_ping_command(address), 30)
            for address in addresses.values()
        )
    collected = collected.merged(
        collect_verify_commands(runtime, commands, nodes=collected.nodes)
    )
    checks = {
        "nodes_deployed": nodes_deployed(collected, (*addresses, "client")),
        "controller_ipv4": host_has_ipv4(
            collected, "controller", addresses["controller"]
        ),
        "client_reaches_controller": ping_ok(
            collected, "client", addresses["controller"], count=3
        ),
        "k3s_nodes_ready": ready_nodes == len(addresses),
        "metallb_ready": "Running"
        in exec_or_empty(
            collected,
            "controller",
            "kubectl get pods -n metallb-system --no-headers",
            timeout=60,
        ),
        "llm_d_namespace": k8s_namespace_phase_active(ns_phase),
        "gateway_addressed": gateway_addr.startswith("200.0.0."),
        "models_http": http_ok(collected, "client", models_url),
    }
    details = {
        "ready_nodes": ready_nodes,
        "gateway_addr": gateway_addr,
        "models_url": models_url,
    }
    if full:
        unreachable = ping_unreachable(collected, "client", addresses.values())
        unready = _unready_serving_pods(collected)
        checks.update(
            client_ipv4=host_has_ipv4(collected, "client", "200.0.0.7"),
            client_reaches_k3s_nodes=not unreachable,
            serving_pods_ready=not unready,
        )
        details["failures"] = {
            "unreachable_k3s_nodes": unreachable,
            "unready_pods": unready,
        }
    return collected.finish(
        build_lab_verify_result(
            scenario_name=scenario_name,
            verified=all(checks.values()),
            checks=checks,
            details=details,
        )
    )


def verify_llmd_lab_startup(
    runtime: LabRuntime, *, scenario_name: str, topo_size: str = "m"
) -> dict[str, Any]:
    return _verify_llmd_lab(
        runtime, scenario_name=scenario_name, full=False, topo_size=topo_size
    )


def verify_llmd_lab(
    runtime: LabRuntime, *, scenario_name: str, topo_size: str = "m"
) -> dict[str, Any]:
    return _verify_llmd_lab(
        runtime, scenario_name=scenario_name, full=True, topo_size=topo_size
    )
