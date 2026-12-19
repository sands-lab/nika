"""Business workloads of the campus, Clos and P4 scenarios stay runnable."""

from __future__ import annotations

import pytest

from nika.config import pkg_path
from nika.net_env.net_env_pool import get_net_env_instance
from nika.traffic.workload import FAN_IN_BURSTS

pytestmark = pytest.mark.unit

SCENARIOS = ("campus_lan", "dc_clos", "sdn_l3_clos", "p4_dc_fabric", "p4_dc_gateway")


@pytest.mark.parametrize("size", ["s", "m", "l"])
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_workload_runs_installed_programs_on_lab_nodes(
    scenario: str, size: str
) -> None:
    env = get_net_env_instance(scenario, topo_size=size)
    workload = env.business_workload()
    assert workload is not None and workload.processes
    assert set(workload.nodes) <= set(env.lab.machines)
    for process in workload.processes:
        assert pkg_path("traffic", "apps", f"{process.app}.py").is_file()


@pytest.mark.parametrize("size", ["s", "m", "l"])
@pytest.mark.parametrize(
    ("scenario", "receiver"),
    [("p4_dc_fabric", "web_2"), ("p4_dc_gateway", "service_1_1")],
)
def test_fan_in_receiver_has_several_workers(
    scenario: str, receiver: str, size: str
) -> None:
    workload = get_net_env_instance(scenario, topo_size=size).business_workload()
    assert workload.targets(FAN_IN_BURSTS) == [(receiver,)]
    front = next(p for p in workload.processes if "aggregator" in p.args)
    assert front.node == receiver
    assert front.args.count("--worker") >= 2


def test_campus_load_balancer_scheduling_is_set_at_deploy(monkeypatch):
    from unittest.mock import MagicMock
    from nika.net_env.native_routers import NativeRouterEnv

    env = get_net_env_instance("campus_lan", topo_size="s")
    assert env.lab.machines["load_balancer"].get_cpu(1000) == 500
    assert "nice -n 19 /usr/sbin/nginx" in env.lab.fs.readtext("load_balancer.startup")
    runtime = MagicMock()
    runtime.exec.return_value = "Cpus_allowed_list:\t2-5,8\n"
    monkeypatch.setattr(NativeRouterEnv, "deploy", lambda self: None)
    monkeypatch.setattr(env, "_build_runtime", lambda: runtime)
    env.deploy()
    runtime.get_container.assert_called_once_with("load_balancer")
    call = runtime.get_container.return_value.update.call_args
    assert call is not None
    assert call.kwargs["cpuset_cpus"] in {"2", "3", "4", "5", "8"}
    runtime.exec.return_value = "[TIMEOUT]"
    env.deploy()


def test_campus_lab_pcs_refresh_the_catalog_with_gzip() -> None:
    workload = get_net_env_instance("campus_lan", topo_size="l").business_workload()
    syncing = {p.node for p in workload.processes if "--gzip" in p.args}
    assert syncing and all(node.startswith("pc_2_") for node in syncing)
    assert len(syncing) == 64


@pytest.mark.parametrize("size", ["s", "m", "l"])
def test_sdn_web_traffic_stays_within_the_fabric_budget(size: str) -> None:
    workload = get_net_env_instance("sdn_l3_clos", topo_size=size).business_workload()
    rates = [
        float(p.args[p.args.index("--max-kbps") + 1])
        for p in workload.processes
        if p.app == "browser"
    ]
    assert rates and all(rate > 0 for rate in rates)
    assert sum(rates) <= 6000
