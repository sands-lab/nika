"""Contract tests for test-path failure symptom metadata."""

import pytest

from nika.failures.registry import failure_names
from nika.validation.symptom import (
    get_symptom_contract,
    list_symptom_contracts,
)
from nika.validation.symptom.custom import get_custom_probes
from nika.validation.symptom.types import ProbePath

pytestmark = pytest.mark.contract


def test_registered_symptom_contracts(subtests) -> None:
    listed = {c.failure: c for c in list_symptom_contracts()}
    for failure in failure_names():
        with subtests.test(failure=failure):
            contract = listed[failure]
            assert get_symptom_contract(failure) == contract
            assert contract.probe
            probes = get_custom_probes(failure)
            if contract.probe == "custom":
                assert probes is not None
                assert callable(probes.baseline)
                assert callable(probes.symptom)
            else:
                assert probes is None


def test_gray_probe_bounds() -> None:
    from nika.validation.symptom.gray_probes import probe_gray_packet_loss

    class _Runtime:
        def exec(self, host, cmd, timeout=10.0):
            return (
                "100 packets transmitted, 97 received, 3.0% packet loss, time 99000ms\n"
                "rtt min/avg/max/mdev = 0.1/0.2/0.3/0.1 ms"
            )

    ok, details = probe_gray_packet_loss(
        _Runtime(),
        ProbePath(src_host="pc1", dst_ip="10.0.0.2"),
    )
    assert ok
    assert details["loss_percent"] == 3.0


def test_parse_ping_stats_loss() -> None:
    from nika.probes.network import parse_ping_stats

    output = (
        "20 packets transmitted, 10 received, 50% packet loss, time 19000ms\n"
        "rtt min/avg/max/mdev = 0.045/0.052/0.061/0.004 ms"
    )
    stats = parse_ping_stats(output, count=20)
    assert stats.received == 10
    assert stats.loss_percent == 50.0
    assert stats.rtt_avg_ms == 0.052


@pytest.mark.parametrize(
    "expect,before,after,expected,evidence",
    [
        (
            "unreachable",
            {"ping_ok": True},
            {"ping_ok": False},
            True,
            {"ping_broke": True},
        ),
        (
            "unreachable",
            {"ping_ok": True, "mtu_blackhole": False},
            {"ping_ok": True, "mtu_blackhole": True},
            True,
            {"mtu_blackhole": True},
        ),
        (
            "unreachable",
            {"ping_ok": True, "mtu_frag_needed": True},
            {"ping_ok": True, "mtu_frag_needed": True},
            False,
            {"mtu_frag_needed": True},
        ),
        (
            "gray_loss",
            {"loss_percent": 0.0},
            {"loss_percent": 2.5},
            True,
            {"after_loss": 2.5},
        ),
        ("loss_increased", {}, {"loss_percent": 65.0}, False, {"before_loss": 0.0}),
        (
            "degraded",
            {"http_ok": True, "http_time_ms": 839.505},
            {"http_ok": True, "http_time_ms": 840.446},
            False,
            {"absolute_slow": False},
        ),
        (
            "degraded",
            {"http_time_ms": 5.0},
            {"http_time_ms": 800.0},
            True,
            {"absolute_slow": True},
        ),
        (
            "degraded",
            {"rtt_avg_ms": 1.0, "http_time_ms": None},
            {"rtt_avg_ms": 20.0, "http_time_ms": None},
            True,
            {"slower_rtt": True},
        ),
        (
            "degraded",
            {"loss_percent": 0.0, "ping_ok": True},
            {"loss_percent": 65.0, "ping_ok": True, "rtt_avg_ms": 4120.0},
            True,
            {"loss_degraded": True},
        ),
        (
            "degraded",
            {"loss_percent": None, "ping_ok": None},
            {"loss_percent": 65.0, "ping_ok": True},
            False,
            {"loss_degraded": False},
        ),
        (
            "degraded",
            {"rtt_avg_ms": 2.0, "http_time_ms": 2.0},
            {"rtt_avg_ms": 4.0, "http_time_ms": 4.0},
            True,
            {"slower_rtt": True, "slower_http": False},
        ),
        (
            "isolation",
            {"symptom_ok": True},
            {"symptom_ok": False},
            False,
            {"control_intact": False},
        ),
        (
            "isolation",
            {"symptom_ok": True},
            {"symptom_ok": False, "control_ok": True},
            True,
            {"control_intact": True},
        ),
        (
            "isolation",
            {},
            {"symptom_ok": False, "control_ok": True},
            False,
            {"symptom_broken": False},
        ),
    ],
)
def test_probe_transition(expect, before, after, expected, evidence):
    from nika.validation.symptom.compare import compare_symptom

    ok, details = compare_symptom(before, after, expect)
    assert ok is expected
    assert evidence.items() <= details["observed"].items()


def test_compare_symptom_needs_a_measured_control_plane() -> None:
    from nika.validation.symptom.compare import compare_symptom

    unmeasured = {"ping_ok": True, "control_plane_ok": None}
    assert not compare_symptom(unmeasured, unmeasured, "control_plane_down")[0]
    assert compare_symptom(
        {"control_plane_ok": True}, {"control_plane_ok": False}, "control_plane_down"
    )[0]


@pytest.mark.parametrize("failed", [False, True])
def test_ping_that_cannot_run_is_not_an_unreachable_host(failed) -> None:
    from nika.validation.symptom.path_probes import echo
    from nika.validation.symptom.probe import run_probe_snapshot

    class Runtime:
        def exec(self, node, command, timeout=10):
            if failed:
                raise OSError("docker exec failed")
            return "ping: connect: Network is unreachable"

    path = ProbePath(src_host="pc", dst_ip="192.0.2.1")
    snapshot = run_probe_snapshot(Runtime(), "path_ping", path)
    assert snapshot.ping_ok is False
    assert ("error" in snapshot.extra) is failed
    assert echo(Runtime(), "pc", "192.0.2.1")["measured"] is not failed


def test_silent_http_server_is_a_measurement() -> None:
    from nika.runtime.shared.execution import note_exec_failure
    from nika.validation.symptom.probe import run_probe_snapshot

    class Runtime:
        def exec(self, node, command, timeout=10):
            note_exec_failure(node, command, "timeout after 20s")
            return "[TIMEOUT] Command 'curl' timed out"

    path = ProbePath(src_host="pc", http_url="http://192.0.2.1/")
    snapshot = run_probe_snapshot(Runtime(), "path_http", path)
    assert snapshot.http_ok is False
    assert "error" not in snapshot.extra


def test_symptom_helpers_are_gone_before_an_agent_enters(monkeypatch) -> None:
    import re
    from pathlib import Path
    from types import SimpleNamespace

    import nika.validation.symptom as package
    from nika.remote.snapshot import SymptomBaseline

    remaining = ["pc1"]
    commands = []

    class Runtime:
        def list_nodes(self):
            return ["pc1", "pc2"]

        def exec(self, node, command, timeout=10):
            commands.append(node)
            return "" if node in remaining else "CLEAN"

    failure = SimpleNamespace(
        root_cause_name="link_down",
        scenario_name="dc_clos",
        net_env=SimpleNamespace(topo_size="s"),
        runtime=Runtime(),
    )
    healthy = {"ok": False}
    monkeypatch.setattr(
        "nika.validation.symptom.evaluate.evaluate_symptom",
        lambda *_a, **_k: (healthy["ok"], {}),
    )
    monkeypatch.setattr(
        "nika.execution.presence.recheck_artifact_with_retry",
        lambda *_: {"present": True},
    )
    baseline = SymptomBaseline("s", "agent", "link_down", None)
    assert not baseline.check(failure, None)["ok"]
    assert not commands  # The next attempt still needs the helpers.
    healthy["ok"] = True
    with pytest.raises(RuntimeError, match="pc1"):
        baseline.check(failure, None)
    remaining.clear()
    assert baseline.check(failure, None)["ok"]

    # A helper that outlives its check must carry the marker that removes it.
    for source in Path(package.__file__).parent.glob("*_probes.py"):
        starts = re.findall(r"nohup (?!timeout )(\S+)", source.read_text())
        assert len(starts) == (source.name == "corruption_probes.py"), source.name
