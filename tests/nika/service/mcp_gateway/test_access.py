from __future__ import annotations

import pytest

from nika.benchmark_engine.protocol import AccessPolicy
from nika.mcp.gateway.access import decide_diagnosis_access, session_node_access

pytestmark = pytest.mark.unit


def test_role_policy_restricts_tool_and_node_role() -> None:
    policy = {
        "tools": ["iosxr_exec", "exec_shell"],
        "node_roles": ["router"],
        "node_ids": [],
    }
    roles = {"router1": "router", "pc1": "host"}
    assert decide_diagnosis_access(
        policy=policy,
        tool_name="iosxr_exec",
        arguments={"router_name": "router1", "command": "show route"},
        node_roles=roles,
    ).allowed
    denied = decide_diagnosis_access(
        policy=policy,
        tool_name="exec_shell",
        arguments={"host_name": "pc1", "command": "hostname"},
        node_roles=roles,
    )
    assert not denied.allowed
    assert denied.reason == "node_not_allowed"
    assert not decide_diagnosis_access(
        policy=policy,
        tool_name="routeros_exec",
        arguments={"router_name": "router1", "command": "/ip route print"},
        node_roles=roles,
    ).allowed


def test_vendor_cli_checks_target_node() -> None:
    decision = decide_diagnosis_access(
        policy={"tools": ["routeros_exec"], "node_roles": ["router"], "node_ids": []},
        tool_name="routeros_exec",
        arguments={"router_name": "pc1", "command": "/ip route print"},
        node_roles={"pc1": "host"},
    )
    assert not decision.allowed
    assert decision.reason == "node_not_allowed"


def test_explicit_node_id_is_an_exception_to_role_range() -> None:
    decision = decide_diagnosis_access(
        policy={"tools": ["exec_shell"], "node_roles": ["router"], "node_ids": ["pc1"]},
        tool_name="exec_shell",
        arguments={"host_name": "pc1", "command": "hostname"},
        node_roles={"pc1": "host"},
    )
    assert decision.allowed


_RESTRICTED = {"tools": ["*"], "node_roles": ["host"], "node_ids": []}
_ROLES = {"pc1": "host", "pc2": "host", "router1": "router", "onos": "controller"}


@pytest.fixture
def deployed_node_access() -> dict:
    roles, collectors = session_node_access(
        {
            "metadata": {
                "telemetry": {"collector": "telemetry_collector"},
                "machine_identities": {
                    "telemetry_collector": {
                        "role": "infrastructure",
                        "capabilities": ["linux", "netflow", "prometheus"],
                    },
                    "collector": {
                        "role": "infrastructure",
                        "capabilities": ["linux", "telemetry"],
                    },
                    "router1": {"role": "router"},
                    "pc1": {"role": "host"},
                    "switch1": {"role": "switch", "capabilities": ["telemetry"]},
                    "telemetry_switch": {"role": "infrastructure"},
                    "controller": {"role": "controller"},
                    "dns": {"role": "service", "service_type": "dns"},
                    "dhcp": {"role": "service", "service_type": "dhcp"},
                    "routinator": {"role": "infrastructure", "capabilities": ["rtr"]},
                },
            },
        }
    )
    return {"node_roles": roles, "collector_nodes": collectors}


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("exec_shell", {"host_name": "telemetry_collector"}),
        ("sonic_exec_cli", {"device_name": "telemetry_collector"}),
        ("iosxr_exec", {"router_name": "telemetry_collector"}),
        ("packet_capture_start", {"device": "telemetry_collector"}),
        ("run_pingmesh_snapshot", {"sources": ["pc1", "collector"]}),
        ("exec_shell", {"host_name": "collector"}),
    ],
)
def test_default_policy_denies_direct_collector_targets(
    deployed_node_access, tool, arguments
) -> None:
    decision = decide_diagnosis_access(
        policy=AccessPolicy().model_dump(),
        tool_name=tool,
        arguments=arguments,
        **deployed_node_access,
    )
    assert (decision.allowed, decision.reason) == (False, "collector_target_denied")


@pytest.mark.parametrize(
    ("tool", "collector"),
    [
        ("prometheus_query", "telemetry_collector"),
        ("flow_records", "telemetry_collector"),
        ("syslog_query", "telemetry_collector"),
        ("int_query_telemetry", "collector"),
    ],
)
def test_collector_queries_honor_tool_and_role_allowlists(
    deployed_node_access, tool, collector
) -> None:
    def decide(policy: AccessPolicy):
        return decide_diagnosis_access(
            policy=policy.model_dump(),
            tool_name=tool,
            arguments={},
            **deployed_node_access,
        )

    default = decide(AccessPolicy())
    assert (default.allowed, default.targets) == (True, (collector,))
    assert decide(AccessPolicy(tools=[tool], node_roles=["infrastructure"])).allowed
    assert decide(AccessPolicy(tools=["exec_shell"])).reason == "tool_not_allowed"
    assert decide(AccessPolicy(node_roles=["router"])).reason == "node_not_allowed"


@pytest.mark.parametrize(
    ("node", "reason"),
    [
        ("router1", "shell_role_not_allowed"),
        ("pc1", ""),
        ("switch1", "shell_role_not_allowed"),
        ("telemetry_switch", "node_role_direct_exec_denied"),
        ("controller", ""),
        ("dns", ""),
        ("dhcp", ""),
        ("routinator", "node_role_direct_exec_denied"),
    ],
)
def test_default_shell_roles_with_collectors(deployed_node_access, node, reason):
    decision = decide_diagnosis_access(
        policy=AccessPolicy().model_dump(),
        tool_name="exec_shell",
        arguments={"host_name": node},
        **deployed_node_access,
    )
    assert (decision.allowed, decision.reason) == (not reason, reason)


def test_collector_protection_applies_with_explicit_node_id(
    deployed_node_access,
) -> None:
    decision = decide_diagnosis_access(
        policy=AccessPolicy(
            tools=["exec_shell"],
            node_roles=["router"],
            node_ids=["telemetry_collector"],
        ).model_dump(),
        tool_name="exec_shell",
        arguments={"host_name": "telemetry_collector"},
        **deployed_node_access,
    )
    assert (decision.allowed, decision.reason) == (False, "collector_target_denied")


def test_every_registered_tool_declares_its_targets() -> None:
    """Unmapped tools are denied under restricted policies, so map them all."""
    from importlib import import_module

    from nika.mcp.gateway.access import TOOL_NODE_ARGUMENTS
    from nika.mcp.registry import MCP_SERVER_SPECS, SUBMISSION_SERVER

    for name, spec in MCP_SERVER_SPECS.items():
        if name == SUBMISSION_SERVER:
            continue
        mcp = import_module(spec.module).mcp
        for tool in mcp._tool_manager.list_tools():
            assert tool.name in TOOL_NODE_ARGUMENTS, (name, tool.name)
            for arg in TOOL_NODE_ARGUMENTS[tool.name]:
                assert arg in tool.parameters["properties"], (tool.name, arg)


def test_unmapped_tools_require_unrestricted_node_access(deployed_node_access) -> None:
    decision = decide_diagnosis_access(
        policy=_RESTRICTED, tool_name="new_tool", arguments={}, node_roles=_ROLES
    )
    assert (decision.allowed, decision.reason) == (False, "tool_targets_unknown")
    with_collectors = decide_diagnosis_access(
        policy=AccessPolicy().model_dump(),
        tool_name="new_tool",
        arguments={},
        **deployed_node_access,
    )
    assert (with_collectors.allowed, with_collectors.reason) == (
        False,
        "tool_targets_unknown",
    )
    assert decide_diagnosis_access(
        policy={"tools": ["*"], "node_roles": ["*"], "node_ids": []},
        tool_name="new_tool",
        arguments={},
        node_roles=_ROLES,
    ).allowed


def test_list_arguments_and_implicit_targets_are_checked() -> None:
    assert decide_diagnosis_access(
        policy=_RESTRICTED,
        tool_name="iperf_test",
        arguments={"client_host_name": "pc1", "server_host_name": "pc2"},
        node_roles=_ROLES,
    ).allowed
    denied = decide_diagnosis_access(
        policy=_RESTRICTED,
        tool_name="iperf_test",
        arguments={"client_host_name": "pc1", "server_host_name": "router1"},
        node_roles=_ROLES,
    )
    assert denied.reason == "node_not_allowed"
    implicit = decide_diagnosis_access(
        policy=_RESTRICTED,
        tool_name="sdn_onos_rest",
        arguments={},
        node_roles=_ROLES,
    )
    assert (implicit.allowed, implicit.targets) == (False, ("onos",))
    syslog = decide_diagnosis_access(
        policy=_RESTRICTED,
        tool_name="syslog_query",
        arguments={"start_time": "-60"},
        node_roles=_ROLES,
    )
    assert (syslog.allowed, syslog.targets) == (False, ("telemetry_collector",))


def test_ip_targets_pass_default_policy_and_fail_restricted() -> None:
    from nika.run_config.schema import DiagnosisAccessPolicy

    default = DiagnosisAccessPolicy().model_dump()
    args = {"source": "pc1", "destination": "10.0.0.2"}
    assert decide_diagnosis_access(
        policy=default, tool_name="active_tcp_probe", arguments=args, node_roles=_ROLES
    ).allowed
    denied = decide_diagnosis_access(
        policy=_RESTRICTED,
        tool_name="active_tcp_probe",
        arguments=args,
        node_roles=_ROLES,
    )
    assert (denied.allowed, denied.reason) == (False, "unknown_target")


def test_every_scenario_selects_only_mountable_servers() -> None:
    from nika.mcp.registry import MCP_SERVER_SPECS, SUBMISSION_SERVER
    from nika.mcp.registry import select_diagnosis_servers
    from nika.net_env.net_env_pool import (
        list_all_net_envs,
        scenario_supported_backends,
    )

    for scenario in list_all_net_envs():
        for backend in scenario_supported_backends(scenario):
            servers = select_diagnosis_servers(scenario, backend=backend)
            assert len(servers) == len(set(servers)), scenario
            assert SUBMISSION_SERVER not in servers
            specs = [MCP_SERVER_SPECS[name] for name in servers]
            assert all(s.backend in {None, backend} for s in specs), scenario
            assert sum(s.role == "routing" for s in specs) <= 1, scenario


@pytest.mark.parametrize(
    ("tool", "argument"),
    [
        ("exec_shell", "host_name"),
        ("device_read", "host_name"),
        ("iosxr_exec", "router_name"),
        ("routeros_exec", "router_name"),
        ("srl_exec_cli", "device_name"),
        ("sonic_exec_cli", "device_name"),
    ],
)
def test_default_denies_direct_infrastructure_execution_but_keeps_telemetry(
    tool, argument
) -> None:
    policy = {"tools": ["*"], "node_roles": ["*"], "node_ids": []}
    roles = {"telemetry_collector": "infrastructure"}
    assert not decide_diagnosis_access(
        policy=policy,
        tool_name=tool,
        arguments={argument: "telemetry_collector"},
        node_roles=roles,
    ).allowed
    for name in (
        "prometheus_query",
        "syslog_query",
        "flow_coverage",
        "flow_records",
        "nfdump",
    ):
        assert decide_diagnosis_access(
            policy=policy, tool_name=name, arguments={}, node_roles=roles
        ).allowed


def test_session_policy_uses_recorded_inventory_including_attached_collectors(
    monkeypatch,
) -> None:
    from nika.mcp.gateway.access import node_roles_for_session
    from nika.utils.session_store import SessionStore

    monkeypatch.setattr(
        SessionStore,
        "get_session",
        lambda self, session: {
            "metadata": {
                "machine_identities": {
                    "telemetry_collector": {
                        "role": "infrastructure",
                        "capabilities": ["netflow"],
                    },
                    "pc": {"role": "host"},
                }
            }
        },
    )
    assert node_roles_for_session("session") == {
        "telemetry_collector": "infrastructure",
        "pc": "host",
    }
