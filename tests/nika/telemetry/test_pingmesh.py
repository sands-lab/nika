"""Endpoint inventory, topology grouping, rotation, and expected isolation."""

import math

import pytest

from nika.net_env.net_env_pool import get_net_env_instance
from nika.telemetry import pingmesh
from nika.telemetry.pingmesh_targets import TARGET_BUDGET, all_targets, target_batch

pytestmark = pytest.mark.unit


def test_endpoints_come_from_inventory_and_groups_from_topology() -> None:
    env = get_net_env_instance("dc_clos", backend="kathara", topo_size="s")
    plan = pingmesh.topology_plan(env)
    assert plan["endpoints"]
    for name, endpoint in plan["endpoints"].items():
        identity = env.machine_identities[name]
        assert (
            identity.role.value in {"host", "service"} or identity.reachability_target
        )
        assert endpoint["interfaces"]
        assert any(endpoint["group"] in str(link) for link in env.get_topology())


def test_rotating_mesh_covers_all_pairs_and_respects_probe_budget() -> None:
    endpoints = {
        f"arbitrary_{i}": {
            "address": f"10.0.0.{i + 1}",
            "management": f"172.28.0.{i + 1}",
            "group": str(i // 5),
            "service": None,
        }
        for i in range(30)
    }
    targets = all_targets(endpoints, [[["arbitrary_0"], ["arbitrary_1"]]])
    assert len(targets) == 30 * 29 * 2
    seen = set()
    for turn in range(math.ceil(len(targets) / TARGET_BUDGET)):
        batch = target_batch(targets, turn)
        assert len(batch) <= TARGET_BUDGET
        for row in batch:
            labels = row["labels"]
            seen.add((labels["source"], labels["target"], labels["module"]))
            assert row["targets"][0].endswith(":9115")
            assert labels["__param_target"].startswith("10.0.0.")
    assert len(seen) == len(targets)
    isolated = [
        r
        for r in targets
        if r["labels"]["source"] == "arbitrary_0"
        and r["labels"]["target"] == "arbitrary_1"
    ]
    assert all(r["labels"]["expected"] == "isolated" for r in isolated)
    assert target_batch(targets, 0) == target_batch(
        targets, math.ceil(len(targets) / TARGET_BUDGET)
    )


def test_declared_service_modules_and_minimum_interval() -> None:
    endpoints = {
        "a": {
            "address": "10.0.0.1",
            "management": "172.28.0.1",
            "group": "r",
            "service": None,
        },
        "b": {
            "address": "10.0.0.2",
            "management": "172.28.0.2",
            "group": "r",
            "service": "web",
        },
    }
    rows = all_targets(endpoints, [])
    assert {r["labels"]["module"] for r in rows} == {"tcp_connect", "icmp", "http"}
    assert pingmesh.scrape_job()["scrape_interval"] == "15s"
    assert pingmesh.scrape_job()["scrape_timeout"] == "14s"
    assert "file_sd_configs" not in pingmesh.scrape_job()
    assert pingmesh.scrape_job()["http_sd_configs"][0]["url"].endswith(":9103/targets")
    assert pingmesh.MODULES["tcp_connect"]["timeout"] == "12s"


def test_collectors_share_host_probe_budget_and_release_it(tmp_path) -> None:
    import fcntl

    from nika.telemetry.pingmesh_targets import host_budget

    first = tmp_path / "a.lease"
    second = tmp_path / "b.lease"
    with first.open("w") as a, second.open("w") as b:
        fcntl.flock(a, fcntl.LOCK_EX)
        fcntl.flock(b, fcntl.LOCK_EX)
        assert host_budget(first) + host_budget(second) == TARGET_BUDGET
        assert host_budget(first) == TARGET_BUDGET // 2
        fcntl.flock(b, fcntl.LOCK_UN)
        assert host_budget(first) == TARGET_BUDGET


def test_kubernetes_probers_use_host_network_cached_images_and_matching_mounts() -> (
    None
):
    import base64
    import json
    import shlex
    from types import SimpleNamespace

    calls = []
    runtime = SimpleNamespace(
        exec=lambda node, command, timeout: calls.append((node, command))
    )
    pingmesh.start_kubernetes_probers(
        runtime,
        "control",
        {"endpoint": {"address": "10.0.0.1", "pod_image": "cached:workload"}},
    )
    manifest = json.loads(base64.b64decode(shlex.split(calls[0][1])[2]))
    spec = manifest["items"][0]["spec"]
    assert spec["hostNetwork"] and spec["nodeName"] == "endpoint"
    assert spec["containers"][0]["image"].startswith(
        "prom/blackbox-exporter:v0.23.0@sha256:"
    )
    assert all(c["imagePullPolicy"] == "Never" for c in spec["containers"])
    responder = spec["containers"][1]
    assert responder["readinessProbe"]["tcpSocket"] == {
        "host": "10.0.0.1",
        "port": 9116,
    }
    assert responder["command"][1] == responder["volumeMounts"][0]["mountPath"]
    assert responder["volumeMounts"][0]["name"] in {v["name"] for v in spec["volumes"]}


def test_dns_responsiveness_accepts_authoritative_refusal_and_dual_service():
    from nika.net_env.net_env_pool import get_net_env_instance

    env = get_net_env_instance("dc_clos", topo_size="s")
    plan = pingmesh.topology_plan(env)
    assert plan["endpoints"]["web_1"]["service"] == "dns"
    assert plan["endpoints"]["web_1"]["http"]
    dns = pingmesh.MODULES["dns"]["dns"]
    assert "REFUSED" in dns["valid_rcodes"]
    assert "SERVFAIL" not in dns["valid_rcodes"]


_SUPPORTED = '{"data":{"result":[{"metric":{},"value":[0,"2"]}]}}'


def _target(job: str, health: str = "up") -> dict:
    return {"labels": {"job": job}, "health": health}


def _prometheus(targets: list[dict], supported: str = _SUPPORTED):
    import json
    from types import SimpleNamespace

    def execute(_node, command, timeout=None):
        if "/api/v1/query" in command:
            return supported
        return json.dumps({"data": {"activeTargets": targets}})

    return SimpleNamespace(exec=execute)


def test_readiness_checks_exporter_http_health_on_minimal_nodes(monkeypatch):
    import json
    from types import SimpleNamespace

    monkeypatch.setattr(pingmesh, "process_running", lambda *_: True)
    calls = []

    def execute(node, command, timeout):
        calls.append((node, command))
        if node == "collector":
            if "/api/v1/targets" in command:
                return json.dumps(
                    {
                        "data": {
                            "activeTargets": [
                                _target("pingmesh"),
                                _target("pingmesh_status"),
                            ]
                        }
                    }
                )
            if "/api/v1/query" in command:
                return _SUPPORTED
            return "probe_budget 128"
        return "200\n" if "urllib.request" in command else "pgrep: not found"

    runtime = SimpleNamespace(exec=execute)
    assert not pingmesh.running(runtime, "collector", {})
    assert pingmesh.running(runtime, "collector", {"worker": "172.28.0.1"})
    assert any("/-/healthy" in command for _, command in calls)
    runtime.exec = lambda *_args, **_kwargs: (
        '{"data":{"activeTargets":[{"labels":{"job":"pingmesh"},"health":"down"}]}}'
    )
    assert not pingmesh._scrapes_running(runtime, "collector")
    runtime.exec = lambda *_args, **_kwargs: ""
    assert not pingmesh.running(runtime, "collector", {"worker": "172.28.0.1"})


@pytest.mark.parametrize(
    "health,ready",
    [
        (["unknown"], False),
        (["up", "unknown"], True),
        (["up", "down", "unknown"], False),
    ],
)
def test_readiness_distinguishes_rotated_targets_from_failed_scrapes(health, ready):
    targets = [_target("pingmesh", state) for state in health]
    runtime = _prometheus([*targets, _target("pingmesh_status")])
    assert pingmesh._scrapes_running(runtime, "collector") is ready


@pytest.mark.parametrize(
    "targets,supported",
    [
        ([_target("pingmesh")], _SUPPORTED),
        ([_target("pingmesh"), _target("pingmesh_status", "unknown")], _SUPPORTED),
        ([_target("pingmesh"), _target("pingmesh_status")], '{"data":{"result":[]}}'),
        ([_target("pingmesh"), _target("pingmesh_status")], "not json"),
    ],
)
def test_readiness_waits_for_status_scrape_and_a_supported_endpoint(targets, supported):
    """Latency calibration reads pingmesh_endpoint_supported right after start."""
    runtime = _prometheus(targets, supported)
    assert not pingmesh._scrapes_running(runtime, "collector")


def test_kubernetes_probers_clear_only_their_own_startup_warnings() -> None:
    from types import SimpleNamespace

    calls = []
    runtime = SimpleNamespace(
        exec=lambda node, command, timeout: calls.append((node, command))
    )
    pingmesh.start_kubernetes_probers(
        runtime,
        "control",
        {
            "worker": {"address": "10.0.0.1", "pod_image": "cached:workload"},
            "router": {"address": "10.0.0.2"},
        },
    )
    clear = calls[-1][1]
    assert "delete events" in clear and "type=Warning" in clear
    assert "involvedObject.name" in clear
    assert "endpoint-probe-worker" in clear and "router" not in clear
    assert " -A" not in clear


def test_min3clos_probes_a_served_portal_object():
    env = get_net_env_instance("min3clos")
    plan = pingmesh.topology_plan(env)
    endpoints = {
        name: dict(endpoint, address=f"10.0.0.{i}", management=f"172.28.0.{i}")
        for i, (name, endpoint) in enumerate(plan["endpoints"].items(), 1)
    }
    http = [
        row["labels"]
        for row in all_targets(endpoints, [])
        if row["labels"]["module"] == "http"
    ]
    assert len(http) == 1
    assert http[0]["target"] == "client2"
    assert (
        http[0]["__param_target"]
        == f"http://{endpoints['client2']['address']}/static/index.html?kb=1"
    )


def test_minimal_node_uses_only_declared_data_interface():
    from types import SimpleNamespace

    def execute(node, command, timeout):
        if command == "ip -4 addr show dev eth0":
            return "inet 172.28.1.2/16 scope global eth0\ninet 201.1.1.2/24 scope global eth0"
        return "ip: invalid option -- j"

    runtime = SimpleNamespace(exec=execute)
    assert pingmesh.endpoint_address(runtime, "worker", ["eth0"]) == "201.1.1.2"
    assert pingmesh.endpoint_address(runtime, "worker", ["eth1"]) is None


def test_endpoint_address_follows_declared_interface_order_over_ifindex():
    import json
    from types import SimpleNamespace

    # Kernel ifindex order lists eth1 (private backend) before eth0 (public).
    payload = json.dumps(
        [
            {
                "ifname": "eth1",
                "addr_info": [{"scope": "global", "local": "20.200.0.1"}],
            },
            {
                "ifname": "eth0",
                "addr_info": [{"scope": "global", "local": "10.200.0.7"}],
            },
        ]
    )
    runtime = SimpleNamespace(exec=lambda *_args, **_kwargs: payload)
    assert (
        pingmesh.endpoint_address(runtime, "load_balancer", ["eth0", "eth1"])
        == "10.200.0.7"
    )


def test_effective_target_budget_bounds_large_mesh_rotation_pages() -> None:
    from nika.telemetry.pingmesh_targets import (
        MAX_ROTATION_PAGES,
        MAX_TARGET_BUDGET,
        effective_target_budget,
    )

    assert effective_target_budget(0) == TARGET_BUDGET
    assert effective_target_budget(352) == TARGET_BUDGET
    large_budget = effective_target_budget(9135)
    assert large_budget == math.ceil(9135 / MAX_ROTATION_PAGES)
    assert math.ceil(9135 / large_budget) == MAX_ROTATION_PAGES
    assert effective_target_budget(36984) == MAX_TARGET_BUDGET
    assert effective_target_budget(9072, max_budget=TARGET_BUDGET) == TARGET_BUDGET


def test_campus_pingmesh_uses_fast_health_endpoint() -> None:
    from nika.net_env.net_env_pool import get_net_env_instance

    plan = pingmesh.topology_plan(get_net_env_instance("campus_lan", topo_size="s"))
    for node in (
        "load_balancer",
        "web_server_0",
        "web_server_1",
        "web_server_2",
        "web_server_3",
    ):
        assert plan["endpoints"][node]["http_path"] == "/small"


def test_primary_ipv4_skips_telemetry_management_subnet() -> None:
    from types import SimpleNamespace

    from nika.probes.exec import primary_ipv4

    runtime = SimpleNamespace(
        exec=lambda _host, _cmd, timeout=10: "172.28.0.2/16\n10.1.10.2/24\n"
    )
    assert primary_ipv4(runtime, "br1_corp_pc2") == "10.1.10.2"
    mgmt_only = SimpleNamespace(exec=lambda _host, _cmd, timeout=10: "172.28.0.2/16\n")
    assert primary_ipv4(mgmt_only, "br1_corp_pc2") is None
