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


# Node identities as each platform's environment declares them.
_PLATFORM_IDENTITIES = {
    "ros1": {"role": "router", "capabilities": ["bgp", "linux", "routeros"]},
    "xr1": {"role": "router", "capabilities": ["bgp", "iosxr", "linux"]},
    "frr1": {"role": "router", "capabilities": ["linux", "frr", "bgp"]},
    "srl1": {
        "role": "router",
        "capabilities": ["linux", "nokia_srlinux", "bgp", "srl"],
    },
    "sonic1": {"role": "router", "capabilities": ["linux", "sonic", "bgp", "frr"]},
    "ovs1": {"role": "switch", "capabilities": ["linux", "ovs", "openflow"]},
    "bmv2": {"role": "switch", "capabilities": ["linux", "bmv2", "p4", "p4runtime"]},
    "web1": {"role": "server", "capabilities": ["linux", "http"]},
    "onos": {"role": "controller", "capabilities": ["onos", "openflow"]},
}


@pytest.fixture
def deployed_node_access() -> dict:
    roles, collectors, native_cli = session_node_access(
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
                    **_PLATFORM_IDENTITIES,
                },
            },
        }
    )
    return {
        "node_roles": roles,
        "collector_nodes": collectors,
        "native_cli_nodes": native_cli,
    }


@pytest.mark.parametrize(
    ("node", "tool"), [("ros1", "routeros_exec"), ("xr1", "iosxr_exec")]
)
def test_native_router_shell_points_to_its_cli(
    deployed_node_access, node, tool
) -> None:
    for policy in (
        AccessPolicy().model_dump(),
        {"tools": ["exec_shell"], "node_roles": ["host"], "node_ids": [node]},
    ):
        denied = decide_diagnosis_access(
            policy=policy,
            tool_name="exec_shell",
            arguments={"host_name": node, "command": "ip route"},
            **deployed_node_access,
        )
        assert (denied.allowed, denied.reason) == (False, "native_cli_required")
        assert f"Use {tool} with router_name={node!r}" in denied.hint
    # The traffic tools take caller-supplied arguments for the same shell.
    for traffic_tool, arguments in (
        ("curl_web_test", {"host_name": node, "url": "http://web1"}),
        ("iperf_test", {"client_host_name": "pc1", "server_host_name": node}),
        ("active_tcp_probe", {"source": node, "destination": "pc1"}),
        ("active_tcp_probe", {"source": "pc1", "destination": node}),
    ):
        assert (
            decide_diagnosis_access(
                policy=AccessPolicy().model_dump(),
                tool_name=traffic_tool,
                arguments=arguments,
                **deployed_node_access,
            ).reason
            == "native_cli_required"
        )
    assert decide_diagnosis_access(
        policy=AccessPolicy().model_dump(),
        tool_name=tool,
        arguments={"router_name": node, "command": "show"},
        **deployed_node_access,
    ).allowed


@pytest.mark.parametrize(
    "node",
    sorted(set(_PLATFORM_IDENTITIES) - {"ros1", "xr1"}),
)
def test_linux_platform_shell_is_unchanged(deployed_node_access, node) -> None:
    decision = decide_diagnosis_access(
        policy=AccessPolicy().model_dump(),
        tool_name="exec_shell",
        arguments={"host_name": node, "command": "ip route"},
        **deployed_node_access,
    )
    assert (decision.allowed, decision.hint) == (True, "")
    assert node not in deployed_node_access["native_cli_nodes"]


def test_native_cli_tools_cover_every_native_router_profile() -> None:
    from nika.mcp.gateway.access import NATIVE_CLI_TOOLS, TOOL_NODE_ARGUMENTS
    from nika.platforms.registry import native_kathara_profiles

    assert set(NATIVE_CLI_TOOLS) == native_kathara_profiles()
    for tool in NATIVE_CLI_TOOLS.values():
        assert len(TOOL_NODE_ARGUMENTS[tool]) == 1, tool


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("exec_shell", {"host_name": "telemetry_collector"}),
        ("sonic_exec_cli", {"device_name": "telemetry_collector"}),
        ("iosxr_exec", {"router_name": "telemetry_collector"}),
        ("packet_capture_start", {"device": "telemetry_collector"}),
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
    "node",
    [
        "router1",
        "pc1",
        "switch1",
        "telemetry_switch",
        "controller",
        "dns",
        "dhcp",
        "routinator",
    ],
)
def test_default_policy_allows_shell_on_lab_devices(deployed_node_access, node) -> None:
    assert decide_diagnosis_access(
        policy=AccessPolicy().model_dump(),
        tool_name="exec_shell",
        arguments={"host_name": node},
        **deployed_node_access,
    ).allowed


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

    from agent.runtime.contract import SUBMISSION_SERVER
    from nika.mcp.gateway.access import TOOL_NODE_ARGUMENTS
    from nika.mcp.registry import MCP_SERVER_SPECS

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


def test_implicit_targets_are_checked() -> None:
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
    from agent.runtime.contract import SUBMISSION_SERVER
    from nika.mcp.registry import MCP_SERVER_SPECS, select_diagnosis_servers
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


def test_diagnosis_server_parity_across_catalog() -> None:
    """Pin the ordered server lists before removing ID-based selection."""
    from nika.mcp.registry import select_diagnosis_servers
    from nika.net_env.net_env_pool import list_all_net_envs

    common = ["kathara_base_mcp_server", "packet_capture_mcp_server"]
    kathara = {
        "iosxr_simple_bgp": ["kathara_iosxr_mcp_server"],
        "routeros_simple_bgp": ["kathara_routeros_mcp_server"],
        "isp_abilene_ebgp_rpki": ["kathara_frr_mcp_server"],
        "isp_geant_ebgp_rpki": ["kathara_frr_mcp_server"],
        "p4_dc_fabric": ["kathara_bmv2_mcp_server"],
        "p4_dc_gateway": ["kathara_bmv2_mcp_server", "kathara_telemetry_mcp_server"],
        "sdn_l3_clos": ["kathara_sdn_mcp_server"],
    }
    for name, spec in list_all_net_envs().items():
        for backend in spec.supported_backends:
            profiles = (
                spec.containerlab_device_profiles
                if backend == "containerlab"
                else tuple(spec.device_profiles or ())
            )
            for profile in (None, *profiles):
                if backend == "containerlab":
                    platform = "sonic" if profile == "sonic" else "srl"
                    devices = [f"containerlab_{platform}_mcp_server"]
                elif profile:
                    devices = [f"kathara_{profile}_mcp_server"]
                else:
                    devices = kathara.get(name, [])
                for access, telemetry, extra in (
                    ("auto", (), []),
                    (
                        "kubectl_only",
                        ("netflow", "syslog"),
                        [
                            "kathara_netflow_mcp_server",
                            "kathara_prometheus_mcp_server",
                            "kathara_syslog_mcp_server",
                        ],
                    ),
                ):
                    expected = common + devices + extra
                    if name in {"k8s_lab", "llmd_lab"} and access == "auto":
                        expected.append("k8s_mcp_server")
                    assert (
                        select_diagnosis_servers(
                            name,
                            backend=backend,
                            device_profile=profile,
                            telemetry=telemetry,
                            k8s_access=access,
                        )
                        == expected
                    ), (name, backend, profile, access)


def test_tags_select_tools_independently_of_scenario_id(monkeypatch):
    from nika.mcp.registry import select_diagnosis_servers
    from nika.net_env import net_env_pool

    tags = ["link", "icmp", "pc"]
    monkeypatch.setattr(net_env_pool, "scenario_tags", lambda name: tags)
    common = ["kathara_base_mcp_server", "packet_capture_mcp_server"]
    for name in ("office_pair", "office_bgp_pair", "rpki_p4_sdn_k8s_telemetry"):
        for backend in ("containerlab", "kathara"):
            assert (
                select_diagnosis_servers(name, backend=backend, k8s_access="auto")
                == common
            )
    tags.append("sonic")
    assert select_diagnosis_servers("office_pair", backend="containerlab") == common + [
        "containerlab_sonic_mcp_server"
    ]
    assert select_diagnosis_servers(
        "office_pair", backend="containerlab", device_profile="nokia_srlinux"
    ) == common + ["containerlab_srl_mcp_server"]
