"""Business workloads of the campus, Clos and P4 scenarios stay runnable."""

from __future__ import annotations

import pytest

from nika.config import pkg_path
from nika.net_env.net_env_pool import get_net_env_instance
from nika.traffic.workload import FAN_IN_BURSTS, BusinessWorkload

pytestmark = pytest.mark.unit

FAN_IN_RECEIVERS = {"p4_dc_fabric": "web_2", "p4_dc_gateway": "service_1_1"}


@pytest.mark.parametrize("size", ["s", "m", "l"])
@pytest.mark.parametrize(
    "scenario", ["campus_lan", "dc_clos", "sdn_l3_clos", *FAN_IN_RECEIVERS]
)
def test_workload_programs_and_traffic(scenario: str, size: str) -> None:
    env = get_net_env_instance(scenario, topo_size=size)
    workload = env.business_workload()
    assert workload is not None and workload.processes
    assert set(workload.nodes) <= set(env.lab.machines)
    for process in workload.processes:
        assert pkg_path("traffic", "apps", f"{process.app}.py").is_file()

    if scenario in FAN_IN_RECEIVERS:
        _assert_fan_in_workers(workload, FAN_IN_RECEIVERS[scenario])
    elif scenario == "campus_lan" and size == "l":
        syncing = {p.node for p in workload.processes if "--gzip" in p.args}
        assert len(syncing) == 64
        assert all(node.startswith("pc_2_") for node in syncing)
    elif scenario == "sdn_l3_clos":
        _assert_browser_budget(workload)


def _assert_fan_in_workers(workload: BusinessWorkload, receiver: str) -> None:
    assert workload.targets(FAN_IN_BURSTS) == [(receiver,)]
    front = next(p for p in workload.processes if "aggregator" in p.args)
    assert front.node == receiver
    assert front.args.count("--worker") >= 2


def test_campus_load_balancer_scheduling_is_set_at_deploy(monkeypatch):
    from unittest.mock import MagicMock

    from nika.net_env.native_env import NativeRouterEnv
    from nika.runtime.shared.cpu_pin import expand_cpu_list

    env = get_net_env_instance("campus_lan", topo_size="s")
    # Every campus LB runs NGINX at normal priority on the same CPU budget.
    assert env.lab.machines["load_balancer"].get_cpu(1000) == 80
    startup = env.lab.fs.readtext("load_balancer.startup")
    assert "/usr/sbin/nginx" in startup and "nice" not in startup
    runtime = MagicMock()
    runtime.exec.return_value = "Cpus_allowed_list:\t2-5,8\n"
    monkeypatch.setattr(NativeRouterEnv, "deploy", lambda self: None)
    monkeypatch.setattr(env, "get_runtime", lambda: runtime)
    env.deploy()
    runtime.get_container.assert_called_once_with("load_balancer")
    (call,) = runtime.get_container.return_value.update.call_args_list
    assert int(call.kwargs["cpuset_cpus"]) in expand_cpu_list("2-5,8")
    # A host that cannot report or change the cpuset keeps the default.
    runtime.exec.return_value = "[TIMEOUT]"
    env.deploy()


def _assert_browser_budget(workload: BusinessWorkload) -> None:
    rates = [
        float(p.args[p.args.index("--max-kbps") + 1])
        for p in workload.processes
        if p.app == "browser"
    ]
    assert rates and all(rate > 0 for rate in rates)
    assert sum(rates) <= 6000
