"""Runtime commands skip shell histories without changing what they run."""

from __future__ import annotations

import shlex
import subprocess

import pytest

from nika.runtime.shared.execution import without_shell_history
from nika.service.containerlab.sonic_api import SonicAPIMixin
from nika.service.containerlab.srl_api import SRLAPIMixin
from nika.service.kathara.base_api import KatharaBaseAPI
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


@pytest.mark.parametrize("method", ["iosxr_exec", "routeros_exec", "srl_exec_cli"])
@pytest.mark.parametrize(
    "payload", ["show x'; touch {0}; echo '", "show $(touch {0})", "show `touch {0}`"]
)
def test_router_cli_arguments_stay_in_the_router_cli(method, payload, tmp_path) -> None:
    marker = tmp_path / "shell-ran"
    command = payload.format(marker)
    api = _Recorder()
    getattr(api, method)("r1", command)
    # Stand-ins for the router CLIs print the last argument they receive.
    line = api.calls[0].replace("/pkg/bin/xr_cli", "sr_cli")
    stub = (
        'sr_cli() { for a; do :; done; printf %s "$a"; }; sshpass() { sr_cli "$@"; }; '
    )
    shell = subprocess.run(
        ["bash", "-c", stub + line], capture_output=True, text=True, timeout=30
    )
    assert shell.stdout == command
    assert not marker.exists()


class _HostRecorder(KatharaBaseAPI):
    def __init__(self) -> None:
        self.calls: list[str] = []

    def exec_cmd(self, host_name: str, command: str, timeout: float = 10) -> str:
        self.calls.append(command)
        return ""

    def get_host_ip(self, host_name: str, *args, **kwargs) -> str:
        return "10.0.0.2"


@pytest.mark.parametrize("payload", ["; touch {0}", "$(touch {0})", "`touch {0}`"])
def test_host_tool_arguments_stay_arguments(payload, tmp_path) -> None:
    marker = tmp_path / "shell-ran"
    text = payload.format(marker)
    url = "http://web/?a=1&b=" + text
    api = _HostRecorder()
    api.curl_web_test("h1", url, times=1)
    api.iperf_test("h1", "h2", client_args="-f k " + text, server_args=text)
    # Stand-ins for the programs print the arguments they receive.
    stub = 'curl() { printf \'%s\\n\' "$@"; }; iperf3() { curl "$@"; }; '
    lines = []
    for command in api.calls[:3]:
        shell = subprocess.run(
            ["bash", "-c", stub + command], capture_output=True, text=True, timeout=30
        )
        lines.append(shell.stdout.splitlines())
    assert lines[0][-2:] == ["--", url]
    words = shlex.split(text)
    assert lines[1][-len(words) :] == words
    assert lines[2][-len(words) - 2 :] == ["-f", "k", *words]
    assert not marker.exists()


def test_iperf_test_leaves_no_server_behind() -> None:
    api = _HostRecorder()
    with pytest.raises(ValueError):
        api.iperf_test("h1", "h2", client_args="-f 'k")
    assert api.calls == []


@pytest.mark.parametrize(
    "command",
    [
        "run id",
        "ru id",
        "bash -c id",
        "do run id",
        "show version; run id",
        "configure terminal; do bash -c id",
        "run;id",
        "run|tee /tmp/out",
        "-f",
        " -c /tmp/x",
    ],
)
def test_iosxr_exec_refuses_commands_that_open_the_linux_shell(command) -> None:
    api = _Recorder()
    with pytest.raises(ValueError):
        api.iosxr_exec("r1", command)
    assert api.calls == []


def test_iosxr_exec_allows_pipe_filters() -> None:
    api = _Recorder()
    api.iosxr_exec("r1", "show running-config | include bgp")
    assert len(api.calls) == 1
    assert "show running-config | include bgp" in api.calls[0]


@pytest.mark.parametrize(
    "command",
    [
        "-e",
        " --help",
        "bash",
        "bash -c id",
        "show version; bash -c id",
        "show version | bash",
    ],
)
def test_srl_exec_cli_refuses_flags_and_bash_escape(command) -> None:
    api = _Recorder()
    with pytest.raises(ValueError):
        api.srl_exec_cli("r1", command)
    assert api.calls == []


def test_srl_exec_cli_allows_normal_commands() -> None:
    api = _Recorder()
    api.srl_exec_cli("r1", "show network-instance default protocols bgp neighbor")
    assert len(api.calls) == 1


class _ClabHostRecorder:
    """Minimal ContainerlabBaseAPI subclass recording exec_cmd calls."""

    def __new__(cls, server_ip: str | None = "10.0.0.2"):
        from nika.service.containerlab.base_api import ContainerlabBaseAPI

        class _Impl(ContainerlabBaseAPI):
            def __init__(self) -> None:
                self.calls: list[tuple[str, str]] = []
                self._ip = server_ip
                self.fail_on: int | None = None

            def exec_cmd(
                self, host_name: str, command: str, timeout: float = 10
            ) -> str:
                idx = len(self.calls)
                self.calls.append((host_name, command))
                if self.fail_on == idx:
                    raise RuntimeError(f"exec failure at {idx}")
                return ""

            def _data_plane_ip(self, host_name: str) -> str | None:
                return self._ip

        return _Impl()


class _KatharaHostRecorder(KatharaBaseAPI):
    def __init__(self, server_ip: str | None = "10.0.0.2") -> None:
        self.calls: list[tuple[str, str]] = []
        self._ip = server_ip
        self.fail_on: int | None = None

    def exec_cmd(self, host_name: str, command: str, timeout: float = 10) -> str:
        idx = len(self.calls)
        self.calls.append((host_name, command))
        if self.fail_on == idx:
            raise RuntimeError(f"exec failure at {idx}")
        return ""

    def get_host_ip(self, host_name: str, *args, **kwargs) -> str | None:
        return self._ip


@pytest.mark.parametrize("factory", [_KatharaHostRecorder, _ClabHostRecorder])
@pytest.mark.parametrize(
    "bad_flag",
    [
        "-I /tmp/p",
        "-I/tmp/p",
        "--pidfile=/tmp/p",
        "--logfile /tmp/out",
        "--logfile=/tmp/out",
        "-F /etc/passwd",
        "-uI /tmp/p",
        "-c 1.2.3.4",
        "--client 1.2.3.4",
        "-s",
        "-D",
        "--rsa-public-key-path /etc/passwd",
    ],
)
def test_iperf_test_rejects_dangerous_flags(factory, bad_flag) -> None:
    api = factory()
    with pytest.raises(ValueError, match="not allowed"):
        api.iperf_test("h1", "h2", client_args=bad_flag)
    with pytest.raises(ValueError, match="not allowed"):
        api.iperf_test("h1", "h2", server_args=bad_flag)
    assert api.calls == []


@pytest.mark.parametrize("factory", [_KatharaHostRecorder, _ClabHostRecorder])
@pytest.mark.parametrize("fail_index", [0, 1])
def test_iperf_test_runs_stop_on_start_and_client_errors(factory, fail_index) -> None:
    api = factory()
    api.fail_on = fail_index
    with pytest.raises(RuntimeError, match=f"exec failure at {fail_index}"):
        api.iperf_test("h1", "h2", duration=5)
    # Last command must always be the pidfile-scoped stop on the server.
    assert api.calls[-1][0] == "h2"
    assert "kill" in api.calls[-1][1] and "rm -f /tmp/iperf3-" in api.calls[-1][1]


@pytest.mark.parametrize("factory", [_KatharaHostRecorder, _ClabHostRecorder])
def test_iperf_test_handles_missing_ip_and_validates_bounds(factory) -> None:
    no_ip = factory(server_ip=None)
    assert "Cannot get IP address" in no_ip.iperf_test("h1", "h2", duration=5)
    assert no_ip.calls == []

    api = factory()
    for bad_dur in (0, -1, 301, True):
        with pytest.raises(ValueError, match="duration"):
            api.iperf_test("h1", "h2", duration=bad_dur)
    for bad_times in (0, -2, 101, False):
        with pytest.raises(ValueError, match="times"):
            api.curl_web_test("h1", "http://web/", times=bad_times)
    assert api.calls == []


def test_srl_configure_commits_without_extra_arguments() -> None:
    api = _Recorder()
    with pytest.raises(ValueError):
        api.srl_configure("r1", "set / system information location x")
    assert "commit now" in api.calls[0]
    assert "set / system information location x" in api.calls[0]
