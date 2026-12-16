"""Working tasks retain their deployment and target contracts as sizes expand."""

import pytest

from nika.net_env.net_env_pool import get_net_env_instance
from nika.workflows.benchmark.task_label import format_task_label, parse_task_label

pytestmark = pytest.mark.contract


@pytest.mark.parametrize("scenario", ["k8s_lab", "llmd_lab"])
def test_unsized_labels_and_targets_use_the_default_lab(scenario, working_cases):
    """Working tasks of every size can also use the default medium lab."""
    env = get_net_env_instance(scenario)
    assert env.topo_size == "m"
    cases = [row for row in working_cases if row["scenario"] == scenario]
    assert cases
    for fault in sorted({row["failure"] for row in cases}):
        label = format_task_label(scenario, fault)
        assert parse_task_label(label) == (scenario, "", fault)
    for case in cases:
        for key in ("host_name", "host_name_2", "node_name", "control_node"):
            if target := case.get("inject", {}).get(key):
                assert target in env.lab.machines, case
