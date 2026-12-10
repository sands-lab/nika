"""Runtime commands skip shell histories without changing what they run."""

from __future__ import annotations

import pytest

import shlex
import subprocess

from nika.runtime.shared.execution import without_shell_history
from nika.service.containerlab.sonic_api import SonicAPIMixin
from nika.service.containerlab.srl_api import SRLAPIMixin
from nika.service.lab.iosxr_api import IOSXRAPIMixin
from nika.service.lab.routeros_api import RouterOSAPIMixin

pytestmark = pytest.mark.unit


def test_without_shell_history_redirects_both_history_files() -> None:
    wrapped = without_shell_history("vtysh -c 'show ip route'")
    assert "VTYSH_HISTFILE=/dev/null" in wrapped
    assert "HISTFILE=/dev/null" in wrapped
    assert wrapped.endswith("vtysh -c 'show ip route'")


def test_without_shell_history_exposes_variables_to_the_command() -> None:
    wrapped = without_shell_history('echo "$HISTFILE $VTYSH_HISTFILE"')
    out = subprocess.run(["/bin/sh", "-c", wrapped], capture_output=True, text=True)
    assert out.stdout.split() == ["/dev/null", "/dev/null"]


def test_without_shell_history_keeps_write_commands_intact() -> None:
    cmd = (
        "vtysh -c 'configure terminal' -c 'router bgp 65001' -c 'no neighbor 10.0.0.2'"
    )
    assert without_shell_history(cmd).split("; ", 1)[1] == cmd


class _Recorder(SRLAPIMixin, SonicAPIMixin, IOSXRAPIMixin, RouterOSAPIMixin):
    def __init__(self) -> None:
        self.calls: list[str] = []

    def exec_cmd(self, host_name: str, command: str, timeout: float = 10) -> str:
        self.calls.append(command)
        return ""


@pytest.mark.parametrize(
    "method,command,fragments",
    [
        (
            "srl_exec_cli",
            "enter candidate",
            ["sr_cli", shlex.quote("enter candidate")],
        ),
        ("sonic_exec_cli", "config interface shutdown Ethernet0", ["config"]),
        ("iosxr_exec", "configure", ["xr_cli"]),
        ("routeros_exec", "/ip address remove 0", ["/ip address remove 0"]),
    ],
)
def test_agent_cli_calls_pass_write_commands_through(
    method: str, command: str, fragments: list[str]
) -> None:
    api = _Recorder()
    getattr(api, method)("r1", command)
    assert all(part in api.calls[0] for part in fragments)
    assert "HISTFILE" not in api.calls[0]


def test_srl_configure_commits_without_extra_arguments() -> None:
    api = _Recorder()
    with pytest.raises(ValueError):
        api.srl_configure("r1", "set / system information location x")
    assert "commit now" in api.calls[0]
    assert "set / system information location x" in api.calls[0]
