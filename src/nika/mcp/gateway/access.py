"""Execution-enforced diagnosis access policies and audit records."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from nika.engine_protocol import AccessPolicy, AgentAccess
from nika.platforms import all_platforms, native_cli_tools
from nika.runtime.spec import MachineInventory, NodeRole

# MCP tool names are globally unique today.  The entries name every argument
# that selects a lab node (string or list of strings); the gateway checks all
# supplied targets before the server receives the call.  Tools that touch no
# lab node map to ``()``.  A tool missing from this map is denied whenever the
# policy or collector protection restricts nodes.
TOOL_NODE_ARGUMENTS: dict[str, tuple[str, ...]] = {
    "curl_web_test": ("host_name",),
    "iperf_test": ("client_host_name", "server_host_name"),
    "active_tcp_probe": ("source", "destination"),
    "packet_capture_start": ("device",),
    # Capture ids are only issued by packet_capture_start, which is checked.
    "packet_capture_stop": (),
    "packet_capture_inspect": (),
    "exec_shell": ("host_name",),
    "frr_get_rpki_status": ("device",),
    **{
        platform.cli_tool: (platform.cli_tool_arg,)
        for platform in all_platforms()
        if platform.cli_tool is not None
        and platform.cli_tool != "exec_shell"
        and platform.cli_tool_arg is not None
    },
    "sdn_onos_rest": (),
    "p4rt_exec": (),
    "int_query_telemetry": (),
    **{
        name: ()
        for name in (
            "flow_coverage",
            "flow_timeline",
            "flow_current_load",
            "flow_top_talkers",
            "flow_conversations",
            "flow_records",
            "nfdump",
        )
    },
    "prometheus_query": (),
    "syslog_query": (),
    "k8s_list_events": (),
}


@dataclass(frozen=True)
class ImplicitTargetSpec:
    """Role/capability declaration for a tool whose target is resolved server-side."""

    role: NodeRole
    capability: str | None = None
    default_name: str = ""


# Tools whose target node is resolved by role/capability in the service layer.
_K8S_CONTROL_TARGET = (
    ImplicitTargetSpec(
        role=NodeRole.CONTROLLER, capability="k3s", default_name="controller"
    ),
)
_TELEMETRY_COLLECTOR_TARGET = (
    ImplicitTargetSpec(
        role=NodeRole.INFRASTRUCTURE,
        capability="telemetry",
        default_name="telemetry_collector",
    ),
)
TOOL_IMPLICIT_TARGET_SPECS: dict[str, tuple[ImplicitTargetSpec, ...]] = {
    "sdn_onos_rest": (
        ImplicitTargetSpec(
            role=NodeRole.CONTROLLER, capability="onos", default_name="onos"
        ),
    ),
    "p4rt_exec": (
        ImplicitTargetSpec(
            role=NodeRole.CONTROLLER,
            capability="p4runtime",
            default_name="fabric_mgr",
        ),
    ),
    "int_query_telemetry": (
        ImplicitTargetSpec(
            role=NodeRole.INFRASTRUCTURE,
            capability="telemetry",
            default_name="collector",
        ),
    ),
    **{
        name: _TELEMETRY_COLLECTOR_TARGET
        for name in (
            "flow_coverage",
            "flow_timeline",
            "flow_current_load",
            "flow_top_talkers",
            "flow_conversations",
            "flow_records",
            "nfdump",
        )
    },
    "prometheus_query": _TELEMETRY_COLLECTOR_TARGET,
    "syslog_query": _TELEMETRY_COLLECTOR_TARGET,
    **{
        name: _K8S_CONTROL_TARGET
        for name in TOOL_NODE_ARGUMENTS
        if name.startswith("k8s_")
    },
}


def resolve_implicit_targets(
    tool_name: str,
    *,
    node_roles: dict[str, str],
    collector_nodes: frozenset[str] = frozenset(),
    node_capabilities: dict[str, tuple[str, ...]] | None = None,
) -> tuple[str, ...]:
    """Resolve server-side tool targets from declared roles and capabilities."""
    specs = TOOL_IMPLICIT_TARGET_SPECS.get(tool_name, ())
    if not specs:
        return ()
    resolved: list[str] = []
    caps_by_node = node_capabilities or {}
    for spec in specs:
        if caps_by_node:
            matches = sorted(
                name
                for name, caps in caps_by_node.items()
                if node_roles.get(name) == spec.role.value
                and (spec.capability is None or spec.capability in caps)
            )
            if matches:
                resolved.append(
                    spec.default_name if spec.default_name in matches else matches[0]
                )
                continue
        if spec.capability == "telemetry" and collector_nodes:
            if spec.default_name in collector_nodes:
                resolved.append(spec.default_name)
                continue
            if len(collector_nodes) == 1:
                resolved.append(next(iter(collector_nodes)))
                continue
        if spec.default_name in node_roles:
            resolved.append(spec.default_name)
            continue
        role_matches = sorted(
            name for name, role in node_roles.items() if role == spec.role.value
        )
        if len(role_matches) == 1 and spec.capability is None:
            resolved.append(role_matches[0])
            continue
        if spec.default_name:
            resolved.append(spec.default_name)
    return tuple(resolved)


# Native router capabilities whose container shell is not the router OS, with
# the tool that reaches the router CLI. RouterOS runs as a VM inside a vrnetlab
# wrapper container, and an XRd container's Linux shell sits beside the IOS XR
# control plane, so ``exec_shell`` on these nodes cannot inspect the router.
NATIVE_CLI_TOOLS: dict[str, str] = native_cli_tools()

# Tools that start programs in a node's container, with caller-supplied
# arguments. They are for hosts; native routers accept only their own CLI.
CONTAINER_SHELL_TOOLS = frozenset(
    {"exec_shell", "curl_web_test", "iperf_test", "active_tcp_probe"}
)


@dataclass(frozen=True)
class AccessDecision:
    allowed: bool
    reason: str = ""
    targets: tuple[str, ...] = ()
    # What the agent can do instead; returned with the denial.
    hint: str = ""


def policy_snapshot(*, role: str, policy: Any, node_roles: dict[str, str]) -> dict:
    return {
        "role": role,
        "diagnosis": {
            "tools": list(policy.tools),
            "node_roles": list(policy.node_roles),
            "node_ids": list(policy.node_ids),
        },
        "nodes": {name: node_roles[name] for name in sorted(node_roles)},
        "submission": {"tools": ["submit"]},
    }


def _matches(value: str, allowed: list[str]) -> bool:
    return "*" in allowed or value in allowed


def _argument_targets(value: Any) -> list[str]:
    values = value if isinstance(value, (list, tuple)) else [value]
    return [str(item) for item in values if item is not None and str(item).strip()]


def decide_diagnosis_access(
    *,
    policy: dict,
    tool_name: str,
    arguments: dict[str, Any],
    node_roles: dict[str, str],
    collector_nodes: frozenset[str] = frozenset(),
    native_cli_nodes: dict[str, str] | None = None,
    node_capabilities: dict[str, tuple[str, ...]] | None = None,
) -> AccessDecision:
    if not _matches(tool_name, list(policy.get("tools") or [])):
        return AccessDecision(False, "tool_not_allowed")
    allowed_ids = set(policy.get("node_ids") or [])
    allowed_roles = list(policy.get("node_roles") or [])
    unrestricted = "*" in allowed_roles
    if tool_name not in TOOL_NODE_ARGUMENTS and (not unrestricted or collector_nodes):
        return AccessDecision(False, "tool_targets_unknown")
    names: list[str] = []
    for key in TOOL_NODE_ARGUMENTS.get(tool_name, ()):
        value = arguments.get(key)
        names.extend(_argument_targets(value))
    # Fixed targets let telemetry tools query collectors through their service
    # APIs. Callers cannot select a collector as a direct target.
    if collector_nodes.intersection(names):
        return AccessDecision(False, "collector_target_denied", tuple(names))
    if tool_name in CONTAINER_SHELL_TOOLS:
        for name in names:
            if cli := (native_cli_nodes or {}).get(name):
                (argument,) = TOOL_NODE_ARGUMENTS[cli]
                return AccessDecision(
                    False,
                    "native_cli_required",
                    tuple(names),
                    hint=(
                        f"{name} is a native router; {tool_name} reaches its "
                        f"container, not the router OS. Use {cli} with "
                        f"{argument}={name!r}."
                    ),
                )
    # Wildcard roles allow undeclared targets such as IP addresses. Restricted
    # roles require a declared identity.
    for name in () if unrestricted else names:
        role = node_roles.get(name)
        if role is None:
            return AccessDecision(False, "unknown_target", tuple(names))
        if name not in allowed_ids and not _matches(role, allowed_roles):
            return AccessDecision(False, "node_not_allowed", tuple(names))
    implicit = resolve_implicit_targets(
        tool_name,
        node_roles=node_roles,
        collector_nodes=collector_nodes,
        node_capabilities=node_capabilities,
    )
    targets = (*names, *implicit)
    if not unrestricted:
        for name in implicit:
            role = node_roles.get(name)
            if role is None or (
                name not in allowed_ids and not _matches(role, allowed_roles)
            ):
                return AccessDecision(False, "node_not_allowed", targets)
    return AccessDecision(True, targets=targets)


def _session_identities(row: dict):
    metadata = row.get("metadata") or {}
    if inventory := metadata.get("machine_identities"):
        return MachineInventory.from_dict(inventory).nodes
    from nika.failures.rca.inventory import load_session_offline_net_env

    return load_session_offline_net_env(row).machine_identities


def session_node_capabilities(row: dict) -> dict[str, tuple[str, ...]]:
    """Return declared node capability tuples for role/capability target lookup."""
    return {
        name: tuple(identity.capabilities)
        for name, identity in _session_identities(row).items()
    }


def session_node_access(
    row: dict,
) -> tuple[dict[str, str], frozenset[str], dict[str, str]]:
    """Read node roles, collector targets, and native CLI tools from the lab.

    The native CLI tools map each node that declares a ``NATIVE_CLI_TOOLS``
    capability to the tool that inspects it instead of ``exec_shell``.
    """
    metadata = row.get("metadata") or {}
    identities = _session_identities(row)

    # Shared telemetry records its collector in the deployment plan. INT
    # collectors declare the telemetry capability as infrastructure nodes.
    collectors = {
        name
        for name, identity in identities.items()
        if identity.role is NodeRole.INFRASTRUCTURE
        and "telemetry" in identity.capabilities
    }
    if collector := (metadata.get("telemetry") or {}).get("collector"):
        collectors.add(collector)
    roles = {name: identity.role.value for name, identity in identities.items()}
    native_cli = {
        name: NATIVE_CLI_TOOLS[capability]
        for name, identity in identities.items()
        for capability in identity.capabilities
        if capability in NATIVE_CLI_TOOLS
    }
    return roles, frozenset(collectors), native_cli


def configured_access() -> AgentAccess:
    """The access policy that the run config's ``agent.access.role`` selects."""
    from nika.run_config.loader import get_run_config

    access = get_run_config().agent.access
    return AgentAccess(
        role=access.role,
        policy=AccessPolicy(**access.roles[access.role].model_dump()),
    )
