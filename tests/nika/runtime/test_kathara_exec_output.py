"""Preserve failed commands' output across Kathara execution."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from Kathara.manager.docker.DockerMachine import DockerMachine

from nika.runtime.kathara.patch import patch_kathara_exec_output
from Kathara.exceptions import MachineBinaryError

pytestmark = pytest.mark.unit


def execute(output, *, pid=123):
    api = Mock()
    api.exec_create.return_value = {"Id": "exec-id"}
    api.exec_start.return_value = (output, b"")
    api.exec_inspect.return_value = {"ExitCode": 1, "Pid": pid}
    machine = SimpleNamespace(client=SimpleNamespace(api=api))
    container = SimpleNamespace(id="container-id", labels={"name": "controller"})
    return DockerMachine._exec_run(
        machine, container, ["sh", "-c", "command"], demux=True
    )


def test_unknown_output_encoding():
    assert execute(b"\x81")["output"] == (b"\x81", b"")


def test_nested_exec_error_remains_command_output():
    output = b'OCI runtime exec failed: exec: "sh": executable file not found'
    assert execute(output)["output"] == (output, b"")


def test_outer_missing_executable_is_reported_after_repeat_patch():
    wrapped = DockerMachine._exec_run
    patch_kathara_exec_output()
    assert DockerMachine._exec_run is wrapped
    with pytest.raises(MachineBinaryError):
        execute(
            b'OCI runtime exec failed: exec: "missing": executable file not found',
            pid=0,
        )
