"""Check the candidate Oracle plans against the diagnosis gateway."""

from pathlib import Path

import pytest

from nika.agents.oracle.plan import row_plans, triaged_steps
from nika.benchmark_engine.protocol import AccessPolicy
from nika.mcp.device_read import device_read_argv, device_read_supported
from nika.mcp.gateway.access import (
    SHELL_NODE_ROLES,
    decide_diagnosis_access,
    session_node_access,
)
from nika.problems.rca.inventory import load_session_offline_net_env
from nika.problems.support.oracle_access import device_step
from nika.runtime.spec import MachineInventory, NodeRole
from nika.workflows.benchmark.load_config import load_benchmark_yaml

pytestmark = pytest.mark.contract

_RELEASE = "0.3.0"
_CANDIDATES = Path(__file__).resolve().parents[3] / "benchmark/candidates" / _RELEASE
_POLICY = AccessPolicy().model_dump() | {"shell_node_roles": sorted(SHELL_NODE_ROLES)}
_NATIVE_TOOLS = {
    "iosxr": "iosxr_exec",
    "routeros": "routeros_exec",
    "nokia_srlinux": "srl_exec_cli",
    "sonic": "sonic_exec_cli",
}


def _candidate_rows():
    rows = []
    for split in ("dev", "test"):
        for index, row in enumerate(
            load_benchmark_yaml(_CANDIDATES / f"{split}.yaml", release=_RELEASE)
        ):
            label = "-".join(
                (
                    split,
                    str(index),
                    row["scenario"],
                    row["problem"],
                    row.get("device_profile") or "default",
                )
            )
            rows.append(pytest.param(row, id=label))
    return rows


_ROWS = _candidate_rows()


def test_candidate_inventory_count():
    assert len(_ROWS) == 209


@pytest.mark.parametrize("row", _ROWS)
def test_candidate_oracle_access(row):
    env = load_session_offline_net_env(
        {
            "scenario_name": row["scenario"],
            "scenario_params": row,
            "benchmark_version": _RELEASE,
        }
    )
    node_roles, collectors = session_node_access(
        {
            "metadata": {
                "machine_identities": MachineInventory(env.machine_identities).to_dict()
            }
        }
    )
    plans = row_plans(row, release=_RELEASE)
    assert len(plans) == 1
    (steps,) = triaged_steps([plans[0].playbook])
    assert any(step.evidence for step in steps)

    errors = []
    for index, step in enumerate(steps, start=1):
        if callable(step.args):
            continue
        step = device_step(step, env)
        args = dict(step.args)
        call = f"step {index}: {step.tool}({args})"
        decision = decide_diagnosis_access(
            policy=_POLICY,
            tool_name=step.tool,
            arguments=args,
            node_roles=node_roles,
            collector_nodes=collectors,
        )
        if not decision.allowed:
            errors.append(f"{call}: {decision.reason}")
        for target in decision.targets:
            identity = env.machine_identities.get(target)
            if identity is None:
                continue
            native_tools = {
                tool
                for capability, tool in _NATIVE_TOOLS.items()
                if capability in identity.capabilities
            }
            if step.tool in _NATIVE_TOOLS.values() and step.tool not in native_tools:
                errors.append(f"{call}: {target} lacks the capability for {step.tool}")
            if step.tool == "exec_shell" and identity.role in {
                NodeRole.ROUTER,
                NodeRole.SWITCH,
            }:
                if native_tools and "vtysh" in args["command"]:
                    errors.append(
                        f"{call}: FRR shell command on native router {target}"
                    )
                else:
                    errors.append(f"{call}: {target} requires a device tool")
            if step.tool == "device_read":
                for command in args["commands"]:
                    _, argv = device_read_argv(command)
                    if not device_read_supported(identity, argv):
                        errors.append(f"{call}: {target} does not support {command!r}")

    assert not errors, "\n".join(errors)
