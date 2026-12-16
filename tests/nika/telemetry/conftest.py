"""Exercise the standalone programs installed on nodes and collectors."""

import sys
from unittest.mock import patch

import pytest


class StubRuntime:
    def __init__(self, outputs: str | dict[str, str]) -> None:
        self.outputs = outputs

    def exec(self, name: str, command: str, timeout: float = 10) -> str:
        if isinstance(self.outputs, str):
            return self.outputs
        return "\n".join(
            output for needle, output in self.outputs.items() if needle in command
        )


@pytest.fixture
def stub_runtime():
    return StubRuntime


@pytest.fixture
def scrape(tmp_path):
    def run(script, *replies, collector=False):
        argv = (
            ["exporter.py", "127.0.0.1", "9100", '{"r1": "192.0.2.1"}']
            if collector
            else ["exporter.py", "127.0.0.1", "eth0"]
        )
        program = {"__name__": "exporter"}
        with (
            patch.object(sys, "argv", argv),
            patch("subprocess.check_output", side_effect=replies),
        ):
            exec(compile(script, argv[0], "exec"), program)
            if "OUT" in program:
                target = tmp_path / "sample.prom"
                program["OUT"] = str(target)
                assert program["main"]() == 0
                return target.read_text().splitlines()
            text = program["metrics"]()
            return (text.decode() if isinstance(text, bytes) else text).splitlines()

    return run
