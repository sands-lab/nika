"""Management-network attach stays off the agent topology."""

from __future__ import annotations

import pytest

from nika.net_env.net_env_pool import get_net_env_instance
from nika.telemetry import TELEMETRY_SUBNET, containerlab, management

pytestmark = pytest.mark.unit

_SRL_TOPOLOGY = {
    "name": "dc_clos",
    "mgmt": {
        "ipv4-subnet": "172.100.1.0/24",
        "ipv6-subnet": "3fff:172:100:1::0/64",
    },
    "topology": {
        "nodes": {
            "leaf1": {
                "kind": "nokia_srlinux",
                "mgmt-ipv4": "172.100.1.2",
                "mgmt-ipv6": "3fff:172:100:1::2",
            },
            "leaf2": {
                "kind": "nokia_srlinux",
                "mgmt-ipv4": "172.100.1.3",
                "mgmt-ipv6": "3fff:172:100:1::3",
            },
            "spine": {
                "kind": "nokia_srlinux",
                "mgmt-ipv4": "172.100.1.4",
                "mgmt-ipv6": "3fff:172:100:1::4",
            },
            "client1": {
                "kind": "linux",
                "mgmt-ipv4": "172.100.1.5",
                "mgmt-ipv6": "3fff:172:100:1::5",
            },
            "client2": {
                "kind": "linux",
                "mgmt-ipv4": "172.100.1.6",
                "mgmt-ipv6": "3fff:172:100:1::6",
            },
        },
        "links": [
            {"endpoints": ["leaf1:e1-1", "spine:e1-1"]},
            {"endpoints": ["leaf2:e1-1", "spine:e1-2"]},
            {"endpoints": ["client1:eth1", "leaf1:e1-2"]},
            {"endpoints": ["client2:eth1", "leaf2:e1-2"]},
        ],
    },
}


@pytest.mark.parametrize(
    "scenario",
    ("sdn_l3_clos", "p4_dc_fabric", "p4_dc_gateway"),
)
def test_management_nodes_stay_off_the_topology(scenario: str) -> None:
    net_env = get_net_env_instance(scenario, backend="kathara", topo_size="s")
    management.attach(net_env, ("netflow", "prometheus"))
    switch = net_env.lab.machines[management.TELEMETRY_SWITCH]
    assert switch.interfaces
    for port in switch.interfaces.values():
        assert port.link.is_p2p() and len(port.link.machines) == 2
    topology = str(net_env.get_topology())
    assert management.TELEMETRY_COLLECTOR not in topology
    assert management.TELEMETRY_SWITCH not in topology
    assert "nika_telemetry_" not in topology


@pytest.mark.parametrize(
    ("scenario", "monitored", "unmonitored"),
    (
        # Data center rack hosts are servers the operator monitors.
        ("dc_clos", ("client_1_1", "web_1", "leaf_1"), ()),
        # User PCs are not; the infrastructure serving them is.
        (
            "campus_lan",
            ("web_server_0", "load_balancer", "dns_server", "switch_access_1_1_1"),
            ("pc_1_1_1_1",),
        ),
        # External clients are not; services, BMv2 switches, and the
        # controller are.
        (
            "p4_dc_gateway",
            ("service_1_1", "gateway_1", "leaf_1", "fabric_mgr"),
            ("client_1",),
        ),
    ),
)
def test_node_metrics_follow_the_operator_domain(
    scenario: str, monitored: tuple[str, ...], unmonitored: tuple[str, ...]
) -> None:
    net_env = get_net_env_instance(scenario, backend="kathara", topo_size="s")
    plan = management.attach(net_env, ("prometheus", "syslog"))
    for name in monitored:
        assert "prometheus" in plan["devices"][name]["kinds"], name
    for name in unmonitored:
        assert plan["devices"][name]["kinds"] == ["syslog"], name


def test_unmonitored_hosts_get_no_management_link_for_metrics_alone() -> None:
    net_env = get_net_env_instance("campus_lan", backend="kathara", topo_size="s")
    plan = management.attach(net_env, ("prometheus",))
    assert "pc_1_1_1_1" not in plan["devices"]
    assert "web_server_0" in plan["devices"]


def test_int_collector_exports_only_its_declared_kinds() -> None:
    net_env = get_net_env_instance("p4_dc_gateway", backend="kathara", topo_size="s")
    plan = management.attach(net_env, ("prometheus", "syslog"))
    assert plan["devices"]["collector"]["kinds"] == ["prometheus"]
    assert {"prometheus", "syslog"} <= set(plan["devices"]["spine_1"]["kinds"])
    net_env = get_net_env_instance("p4_dc_gateway", backend="kathara", topo_size="s")
    assert "collector" not in management.attach(net_env, ("syslog",))["devices"]


def test_dc_clos_template_topology_hides_collector() -> None:
    net_env = get_net_env_instance("dc_clos", backend="containerlab")
    topology = str(net_env.get_topology())
    assert management.TELEMETRY_COLLECTOR not in topology
    assert topology == str(
        get_net_env_instance("dc_clos", backend="containerlab").get_topology()
    )


@pytest.mark.parametrize(
    "kinds", [("pingmesh",), ("netflow", "pingmesh", "prometheus", "syslog")]
)
def test_clab_isolated_endpoints_get_a_separate_management_link(kinds):
    from copy import deepcopy

    doc = deepcopy(_SRL_TOPOLOGY)
    client = doc["topology"]["nodes"]["client1"]
    client.pop("mgmt-ipv4")
    client.pop("mgmt-ipv6")
    client["network-mode"] = "none"
    doc["topology"]["links"][-2]["endpoints"][0] = "client1:eth0"
    plan = containerlab.inject_collector(doc, kinds, gnmic=None)
    device = plan["devices"]["client1"]
    assert client["network-mode"] == "none"
    assert device["mgmt_iface"] == "eth1"
    assert device["mgmt_ip"].startswith("172.28.")
    assert {"endpoints": ["client1:eth0", "leaf1:e1-2"]} in doc["topology"]["links"]
    assert any(
        f"client1:{device['mgmt_iface']}" in link["endpoints"]
        and f"{management.TELEMETRY_COLLECTOR}:{device['collector_iface']}"
        in link["endpoints"]
        for link in doc["topology"]["links"]
    )
    setup = management.setup_lines(
        mgmt_iface=device["mgmt_iface"],
        address=device["mgmt_ip"],
        prefixlen=plan["flow_prefixlen"],
        collector=plan["collector_flow_ip"],
    )
    assert "ip link set eth1 master mgmt" in "\n".join(setup)
    assert device["collector_iface"] in plan["collector_ifaces"]


def test_inject_collector_adds_sflow_links_and_mgmt_node() -> None:
    doc = {
        "name": _SRL_TOPOLOGY["name"],
        "mgmt": dict(_SRL_TOPOLOGY["mgmt"]),
        "topology": {
            "nodes": {
                name: dict(cfg)
                for name, cfg in _SRL_TOPOLOGY["topology"]["nodes"].items()
            },
            "links": [dict(link) for link in _SRL_TOPOLOGY["topology"]["links"]],
        },
    }
    plan = containerlab.inject_collector(
        doc, ("netflow", "prometheus"), gnmic="/tmp/gnmic"
    )
    nodes = doc["topology"]["nodes"]
    links = doc["topology"]["links"]
    collector = nodes[management.TELEMETRY_COLLECTOR]
    assert collector["mgmt-ipv4"] == "172.100.1.7"
    assert collector["mgmt-ipv6"] == "3fff:172:100:1::7"
    assert collector["binds"] == ["/tmp/gnmic:/usr/local/bin/gnmic:ro"]
    assert plan["subnet"] == TELEMETRY_SUBNET
    assert plan["collector_flow_ip"].startswith("172.28.")
    assert plan["devices"]["leaf1"]["srl_e1"] == 3
    assert plan["devices"]["leaf1"]["data_e1"] == [1, 2]
    assert {"leaf1:e1-3", f"{management.TELEMETRY_COLLECTOR}:eth1"} <= {
        endpoint for link in links for endpoint in link["endpoints"]
    }
    after = get_net_env_instance("dc_clos", backend="containerlab")
    assert management.TELEMETRY_COLLECTOR not in str(after.get_topology())


def test_multi_router_clab_injects_sflow_on_every_srl_node() -> None:
    doc = {
        "name": "isp_pdh",
        "mgmt": {
            "ipv4-subnet": "172.100.2.0/24",
            "ipv6-subnet": "3fff:172:100:2::0/64",
        },
        "topology": {
            "nodes": {
                "a": {
                    "kind": "nokia_srlinux",
                    "mgmt-ipv4": "172.100.2.2",
                    "mgmt-ipv6": "3fff:172:100:2::2",
                },
                "b": {
                    "kind": "nokia_srlinux",
                    "mgmt-ipv4": "172.100.2.3",
                    "mgmt-ipv6": "3fff:172:100:2::3",
                },
                "c": {
                    "kind": "nokia_srlinux",
                    "mgmt-ipv4": "172.100.2.4",
                    "mgmt-ipv6": "3fff:172:100:2::4",
                },
                "h_a": {"kind": "linux", "mgmt-ipv4": "172.100.2.5"},
                "h_b": {"kind": "linux", "mgmt-ipv4": "172.100.2.6"},
            },
            "links": [
                {"endpoints": ["a:e1-1", "b:e1-1"]},
                {"endpoints": ["b:e1-2", "c:e1-1"]},
                {"endpoints": ["h_a:eth1", "a:e1-2"]},
                {"endpoints": ["h_b:eth1", "b:e1-3"]},
            ],
        },
    }
    plan = containerlab.inject_collector(
        doc, ("netflow", "prometheus"), gnmic="/usr/bin/gnmic"
    )
    nodes = doc["topology"]["nodes"]
    assert management.TELEMETRY_COLLECTOR in nodes
    assert plan["devices"]["a"]["srl_e1"] == 3
    assert plan["devices"]["b"]["srl_e1"] == 4
    assert plan["devices"]["c"]["srl_e1"] == 2
    assert plan["devices"]["h_a"]["srl_e1"] is None
    endpoints = {
        endpoint for link in doc["topology"]["links"] for endpoint in link["endpoints"]
    }
    assert "a:e1-3" in endpoints
    assert "c:e1-2" in endpoints


def test_iosxr_attach_keeps_xr_interfaces_off_the_mgmt_nic() -> None:
    net_env = get_net_env_instance("dc_clos", topo_size="s", device_profile="iosxr")
    before = net_env.lab.machines["spine_1"].get_envs()["XR_INTERFACES"]
    management.attach(net_env, ("prometheus",))
    after = net_env.lab.machines["spine_1"].get_envs()["XR_INTERFACES"]
    assert after == before
    assert (
        f"linux:eth{len(net_env.lab.machines['spine_1'].interfaces) - 1},"
        not in after + ","
    )
    topology = str(net_env.get_topology())
    assert management.TELEMETRY_COLLECTOR not in topology
    assert "nika_telemetry_" not in topology
    assert len(net_env.lab.machines["spine_1"].interfaces) == 5


def test_routeros_attach_bridges_the_management_interface() -> None:
    net_env = get_net_env_instance("dc_clos", topo_size="s", device_profile="routeros")
    before = net_env.lab.machines["spine_1"].get_envs()["CLAB_INTFS"]
    management.attach(net_env, ("netflow", "prometheus"))
    assert (
        int(net_env.lab.machines["spine_1"].get_envs()["CLAB_INTFS"]) == int(before) + 1
    )
    topology = str(net_env.get_topology())
    assert management.TELEMETRY_COLLECTOR not in topology
    assert len(net_env.lab.machines["spine_1"].interfaces) == 5


def test_inject_collector_syslog_only_skips_sflow_links() -> None:
    doc = {
        "name": _SRL_TOPOLOGY["name"],
        "mgmt": dict(_SRL_TOPOLOGY["mgmt"]),
        "topology": {
            "nodes": {
                name: dict(cfg)
                for name, cfg in _SRL_TOPOLOGY["topology"]["nodes"].items()
            },
            "links": [dict(link) for link in _SRL_TOPOLOGY["topology"]["links"]],
        },
    }
    plan = containerlab.inject_collector(doc, ("syslog",), gnmic="/usr/bin/gnmic")
    assert plan["collector_flow_ip"] == ""
    assert "syslog" in plan["kinds"]
    assert all(
        management.TELEMETRY_COLLECTOR not in endpoint
        for link in doc["topology"]["links"]
        for endpoint in link["endpoints"]
    )


def test_inject_collector_prometheus_only_skips_sflow_links() -> None:
    doc = {
        "name": _SRL_TOPOLOGY["name"],
        "mgmt": dict(_SRL_TOPOLOGY["mgmt"]),
        "topology": {
            "nodes": {
                name: dict(cfg)
                for name, cfg in _SRL_TOPOLOGY["topology"]["nodes"].items()
            },
            "links": [dict(link) for link in _SRL_TOPOLOGY["topology"]["links"]],
        },
    }
    plan = containerlab.inject_collector(doc, ("prometheus",), gnmic="/usr/bin/gnmic")
    assert plan["collector_flow_ip"] == ""
    assert plan["devices"]["leaf1"]["srl_e1"] is None
    assert all(
        management.TELEMETRY_COLLECTOR not in endpoint
        for link in doc["topology"]["links"]
        for endpoint in link["endpoints"]
    )


def test_inject_collector_runs_sonic_flow_probes_in_router_netns() -> None:
    doc = {
        "name": "dc_clos",
        "mgmt": {"ipv4-subnet": "172.100.1.0/24"},
        "topology": {
            "nodes": {
                "leaf1": {"kind": "sonic-vs", "mgmt-ipv4": "172.100.1.2"},
                "spine": {"kind": "sonic-vs", "mgmt-ipv4": "172.100.1.4"},
                "client1": {"kind": "linux", "mgmt-ipv4": "172.100.1.5"},
            },
            "links": [
                {"endpoints": ["leaf1:eth1", "spine:eth1"]},
                {"endpoints": ["client1:eth1", "leaf1:eth2"]},
            ],
        },
    }
    plan = containerlab.inject_collector(
        doc, ("netflow", "prometheus", "syslog"), gnmic=None
    )
    nodes = doc["topology"]["nodes"]
    probe = plan["devices"]["leaf1"]["flow_probe"]
    assert nodes[probe]["network-mode"] == "container:leaf1"
    assert "mgmt-ipv4" not in nodes[probe]
    assert probe not in plan["devices"]
    assert plan["devices"]["leaf1"]["data_ports"] == ["Ethernet0", "Ethernet4"]
    assert plan["devices"]["spine"]["data_ports"] == ["Ethernet0"]
    assert plan["devices"]["leaf1"]["interface_aliases"] == {
        "Ethernet0": "eth1",
        "Ethernet4": "eth2",
    }
    assert "flow_probe" not in plan["devices"]["client1"]
    # SONiC exports over the management network, not over extra links.
    assert plan["collector_ifaces"] == []
    assert len(doc["topology"]["links"]) == 2


class _ClabLinuxRuntime:
    """Linux nodes with node_exporter and PingMesh tools; records written files."""

    def __init__(self) -> None:
        self.files: dict[tuple[str, str], str] = {}

    def exec(self, node: str, command: str, *, timeout: float = 10.0) -> str:
        import json

        if "prometheus-node-exporter --version" in command:
            return "node_exporter, version 1.5.0\n/usr/bin/socat\n"
        if "prometheus-blackbox-exporter" in command:
            return "/usr/bin/prometheus-blackbox-exporter\nresponder\n"
        if "ip -j -4 addr show" in command:
            address = {"rack": "10.0.1.10", "server": "10.0.1.11", "pc": "10.0.2.10"}
            return json.dumps(
                [
                    {
                        "ifname": "eth1",
                        "addr_info": [{"scope": "global", "local": address[node]}],
                    }
                ]
            )
        return ""

    def write_file(self, node: str, path: str, content: str) -> None:
        self.files[(node, path)] = content


def test_clab_linux_node_metrics_follow_the_operator_domain() -> None:
    """Monitored hosts export over a VRF link or eth0; unmonitored hosts only probe."""
    import json

    from nika.telemetry import prometheus

    doc = {
        "name": "lab",
        "mgmt": {"ipv4-subnet": "172.100.1.0/24"},
        "topology": {
            # rack takes its kind from the topology defaults.
            "defaults": {"kind": "linux"},
            "nodes": {
                "rack": {"network-mode": "none"},
                "server": {"kind": "linux", "mgmt-ipv4": "172.100.1.5"},
                "pc": {"kind": "linux", "mgmt-ipv4": "172.100.1.6"},
            },
            "links": [
                {"endpoints": ["rack:eth0", "leaf1:e1-1"]},
                {"endpoints": ["server:eth1", "leaf1:e1-2"]},
                {"endpoints": ["pc:eth1", "leaf2:e1-1"]},
            ],
        },
    }
    plan = containerlab.inject_collector(
        doc,
        ("pingmesh", "prometheus"),
        gnmic=None,
        node_metrics={"rack", "server"},
    )
    assert "prometheus" not in plan["devices"]["pc"]["kinds"]
    plan["probe_plan"] = {
        "endpoints": {
            name: {"group": "leaf1", "interfaces": ["eth1"], "service": None}
            for name in ("rack", "server", "pc")
        }
    }
    runtime = _ClabLinuxRuntime()
    configured = containerlab.configure(runtime, plan)

    versions = configured["kinds"]
    assert set(versions["prometheus"]["versions"]) == {"rack", "server"}
    assert set(versions["pingmesh"]["versions"]) == {"rack", "server", "pc"}
    rack = runtime.files[("rack", management.SCRIPT)]
    # One start script per host: VRF setup, PingMesh, and node_exporter.
    assert "master mgmt" in rack
    assert "tcp_responder.py" in rack
    assert "so-bindtodevice=mgmt" in rack
    assert "prometheus-node-exporter" in rack
    server = runtime.files[("server", management.SCRIPT)]
    assert "master mgmt" not in server
    assert "so-bindtodevice" not in server
    for flag in (
        "netdev.device-exclude",
        "netclass.ignored-devices",
        "arp.device-exclude",
    ):
        assert f"--collector.{flag}='^(eth0|lo)$'" in server
    assert "bind=172.100.1.5," in server
    pc = runtime.files[("pc", management.SCRIPT)]
    assert "tcp_responder.py" in pc
    assert "prometheus-node-exporter" not in pc

    config = json.loads(
        runtime.files[(management.TELEMETRY_COLLECTOR, prometheus.PROMETHEUS_CONFIG)]
    )
    node_job = next(
        job for job in config["scrape_configs"] if job["job_name"] == "node"
    )
    assert {
        config["labels"]["node"]: config["targets"][0]
        for config in node_job["static_configs"]
    } == {
        "rack": f"{plan['devices']['rack']['mgmt_ip']}:9100",
        "server": "172.100.1.5:9100",
    }


def test_clab_linux_stubs_can_use_collectors_probe_tools():
    from types import SimpleNamespace

    from nika.net_env.utils.kathara.docker_files.docker_images import nika_image

    class Runtime(_ClabLinuxRuntime):
        def __init__(self):
            super().__init__()
            self.installed = {"rack": set(), "pc": set()}

        def get_container(self, node):
            if node == "telemetry_collector":
                return SimpleNamespace(get_archive=lambda path: ([path.encode()], {}))
            return SimpleNamespace(
                attrs={"Config": {"Image": nika_image("base")}},
                put_archive=lambda directory, data: self.installed[node].add(
                    data.decode()
                ),
            )

        def exec(self, node, command, **kwargs):
            if "prometheus-blackbox-exporter" in command:
                return "\n".join(self.installed[node])
            return super().exec(node, command, **kwargs)

    nodes = {
        name: {"kind": "linux", "mgmt-ipv4": f"172.100.0.{i}"}
        for i, name in enumerate(("rack", "pc"), 2)
    }
    plan = containerlab.inject_collector(
        {"topology": {"nodes": nodes}}, ("pingmesh",), gnmic=None
    )
    plan["probe_plan"] = {
        "endpoints": {
            name: {"interfaces": ["eth1"], "group": name} for name in ("rack", "pc")
        }
    }
    configured = containerlab.configure(Runtime(), plan)
    assert set(configured["kinds"]["pingmesh"]["versions"]) == {"rack", "pc"}
