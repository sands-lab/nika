"""Agent tool arguments reach their program as arguments, never as shell code."""

from __future__ import annotations

import shlex
import subprocess

import pytest

from nika.service.containerlab.srl_api import SRLAPIMixin
from nika.service.kathara.base_api import KatharaBaseAPI
from nika.service.lab.iosxr_api import IOSXRAPIMixin
from nika.service.lab.routeros_api import RouterOSAPIMixin

pytestmark = pytest.mark.unit

PAYLOADS = ["; touch {0}", "$(touch {0})", "`touch {0}`", "x'; touch {0}; echo '"]
# Stand-ins for the programs print the arguments they receive.
STUBS = (
    'curl() { printf \'%s\\n\' "$@"; }; iperf3() { curl "$@"; }; '
    'sr_cli() { curl "$@"; }; sshpass() { curl "$@"; }; '
)


class _Host(KatharaBaseAPI):
    def __init__(self) -> None:
        self.calls: list[str] = []

    def exec_cmd(self, host_name: str, command: str, timeout: float = 10) -> str:
        self.calls.append(command)
        return ""

    def get_host_ip(self, *args, **kwargs) -> str:
        return "10.0.0.2"


class _Router(SRLAPIMixin, IOSXRAPIMixin, RouterOSAPIMixin):
    def __init__(self) -> None:
        self.calls: list[str] = []

    def exec_cmd(self, host_name: str, command: str, timeout: float = 10) -> str:
        self.calls.append(command)
        return ""


def _run(command: str) -> list[str]:
    command = command.replace("/pkg/bin/xr_cli", "curl")
    shell = subprocess.run(
        ["bash", "-c", STUBS + command], capture_output=True, text=True, timeout=30
    )
    return shell.stdout.splitlines()


@pytest.mark.parametrize("payload", PAYLOADS)
def test_host_tool_arguments_stay_arguments(payload, tmp_path) -> None:
    marker = tmp_path / "shell-ran"
    text = payload.format(marker)
    api = _Host()
    api.curl_web_test("h1", "http://web/?a=1&b=" + text, times=1)
    assert _run(api.calls[0])[-2:] == ["--", "http://web/?a=1&b=" + text]
    assert not marker.exists()


@pytest.mark.parametrize("payload", PAYLOADS[:3])
def test_iperf_arguments_stay_arguments(payload, tmp_path) -> None:
    marker = tmp_path / "shell-ran"
    text = payload.format(marker)
    api = _Host()
    api.iperf_test("h1", "h2", client_args="-f k " + text, server_args=text)
    words = shlex.split(text)
    assert _run(api.calls[0])[-len(words) :] == words
    assert _run(api.calls[1])[-len(words) - 2 :] == ["-f", "k", *words]
    assert not marker.exists()


def test_iperf_test_leaves_no_server_behind() -> None:
    api = _Host()
    with pytest.raises(ValueError):
        api.iperf_test("h1", "h2", client_args="-f 'k")
    assert api.calls == []


@pytest.mark.parametrize("method", ["srl_exec_cli", "iosxr_exec", "routeros_exec"])
@pytest.mark.parametrize("payload", PAYLOADS)
def test_router_cli_commands_stay_in_the_router_cli(method, payload, tmp_path) -> None:
    marker = tmp_path / "shell-ran"
    command = payload.format(marker)
    api = _Router()
    getattr(api, method)("r1", command)
    assert _run(api.calls[0])[-1] == command
    assert not marker.exists()
