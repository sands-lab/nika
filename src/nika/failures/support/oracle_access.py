"""Resolve diagnostic shell reads on native routers to their CLI tools."""

from dataclasses import replace

from nika.failures.support.oracle import OracleStep, srl_cli
from nika.failures.support.router_ops import native_router_profile
from nika.runtime.base import RuntimeCapabilityError


def native_step(step: OracleStep, net_env) -> OracleStep:
    """Resolve a concrete step against the target node's declared platform."""
    if step.tool != "exec_shell" or callable(step.args):
        return step
    node = step.args["host_name"]
    profile = native_router_profile(net_env, node)
    if profile is None and not srl_cli(net_env, node):
        return step
    if profile == "sonic":
        from nika.service.containerlab.sonic_api import sonic_cli_command

        command = step.args["command"]
        # SONiC-VS installs control-plane filters in the node's Linux namespace.
        # The gateway exposes this read through exec_shell, outside vtysh.
        if command == "iptables -S":
            return step
        try:
            sonic_cli_command(command)
        except ValueError:
            pass
        else:
            return replace(
                step,
                tool="sonic_exec_cli",
                args={"device_name": node, "command": command},
            )
    raise RuntimeCapabilityError(
        f"No native CLI observation for {node} ({profile or 'SR Linux'}): {step.purpose}"
    )
