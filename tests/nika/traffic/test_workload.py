import time

import pytest

from nika.traffic.workload import BusinessWorkload, WorkloadProcess, start_workload

pytestmark = pytest.mark.unit


class _UpRuntime:
    def exec(self, node, command, timeout=None):
        if "pgrep" in command:
            return "up"
        raise AssertionError(f"unexpected exec: {command}")


def test_start_workload_returns_once_processes_are_up(monkeypatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    start_workload(
        _UpRuntime(),
        BusinessWorkload(processes=(WorkloadProcess("pc1", "file_sync", "filesync"),)),
    )
    assert slept == []


def test_browsers_share_the_business_part_of_a_send_cap() -> None:
    from nika.traffic.workload import pace_browsers

    processes = [
        WorkloadProcess("pc1", "browser", "browser", ("http://a/", "--users", "2")),
        WorkloadProcess("pc1", "browser", "downloader", ("http://a/large.bin",)),
        WorkloadProcess("pc1", "file_sync", "filesync", ("http://a/x",)),
    ]
    assert pace_browsers(processes, None) == processes
    paced = pace_browsers(processes, 1000)
    assert [p.args[-2:] for p in paced[:2]] == [("--max-kbps", "200")] * 2
    assert paced[2] == processes[2]


class _CollectorRuntime:
    def __init__(self, nodes):
        self.nodes = nodes
        self.commands: list[tuple[str, str]] = []

    def list_nodes(self):
        return self.nodes

    def exec(self, node, command, timeout=None):
        self.commands.append((node, command))
        return ""


@pytest.mark.parametrize("with_collector", [True, False])
def test_paused_workload_also_pauses_prometheus_scrapes(monkeypatch, with_collector):
    from nika.telemetry import TELEMETRY_COLLECTOR
    from nika.traffic.workload import paused_workload

    monkeypatch.setattr(time, "sleep", lambda _: None)
    nodes = ["pc1", TELEMETRY_COLLECTOR] if with_collector else ["pc1"]
    runtime = _CollectorRuntime(nodes)
    workload = BusinessWorkload(processes=(WorkloadProcess("pc1", "file_sync", "x"),))
    with paused_workload(runtime, workload, settle_sec=1.0):
        paused = list(runtime.commands)
    resumed = runtime.commands[len(paused) :]
    collector = [(node, cmd) for node, cmd in paused if node == TELEMETRY_COLLECTOR]
    assert collector == (
        [(TELEMETRY_COLLECTOR, "pkill -STOP -x prometheus || true")]
        if with_collector
        else []
    )
    assert any("pkill -STOP" in cmd for node, cmd in paused if node == "pc1")
    assert {cmd.replace("CONT", "STOP") for _, cmd in resumed} == {
        cmd for _, cmd in paused
    }
