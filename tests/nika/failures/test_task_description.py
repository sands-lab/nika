"""Environment briefs must not reveal whether a fault is present."""

from __future__ import annotations

import pytest

from nika.failures.registry import failure_classes
from nika.incident import diagnosis_prompt
from nika.net_env.net_env_pool import get_net_env_instance

pytestmark = pytest.mark.contract

_K8S_LABS = ("k8s_lab", "llmd_lab")


@pytest.mark.parametrize(
    "scenario,size",
    [(scenario, None) for scenario in _K8S_LABS]
    + [
        (scenario, size)
        for scenario in (
            "dc_clos",
            "campus_lan",
            "enterprise_branch",
            "sdn_l3_clos",
            "p4_dc_gateway",
        )
        for size in ("s", "m", "l")
    ],
)
def test_registered_fault_briefs_match_the_healthy_variant(scenario, size) -> None:
    env = get_net_env_instance(scenario, **({"topo_size": size} if size else {}))
    classes = failure_classes()
    expected = diagnosis_prompt(env.get_info())
    if scenario in _K8S_LABS:
        assert "`kubectl` works only on controller" in expected
        assert "faulty" not in expected.lower()
        assert {
            "k8s_coredns_isolated",
            "k8s_networkpolicy_deny",
            "link_down",
        } <= classes.keys()
    for name, cls in classes.items():
        failure = cls(None)
        failure.net_env = env
        assert failure.get_task_description() == expected, (scenario, size, name)
