"""Path probes and scenario-selected endpoints."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nika.failures.link_interface.path_probes import (
    link_path_baseline,
    link_path_lost,
)
from nika.failures.support.path_probes import (
    echo,
    link_probe_path,
)
from nika.runtime.shared.execution import EXEC_TIMEOUT_MARKER
from nika.validation.symptom.probe import resolve_probe_path

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("sequence", ["icmp_seq", "seq"])
def test_echo_counts_unique_replies_from_linux_and_k3s(sequence):
    output = "\n".join(
        f"64 bytes from 192.0.2.1: {sequence}={seq} ttl=63 time=1.2 ms"
        for seq in (0, 1, 1)
    )
    runtime = SimpleNamespace(exec=Mock(return_value=output))
    sample = echo(runtime, "sender", "192.0.2.1", count=3)
    assert sample["received"] == 2
    assert sample["loss_percent"] == 33.3
    assert sample["ttls"] == [63]


def test_detach_probes_numbered_link_from_surviving_peer(monkeypatch):
    from nika.failures.link_interface import path_probes
    from nika.failures.registry import create_failure

    problem = create_failure(["link_detach"], "dc_clos", topo_size="m", offline=True)
    params = problem.resolve_params(
        dict(
            host_name="leaf_4",
            intf_name="eth6",
            observer_device="client_4_2",
            probe_dst_ip="10.0.1.11",
        )
    )
    replies = "\n".join(f"icmp_seq={i} ttl=64" for i in range(1, 11))
    output = f"{replies}\n10 packets transmitted, 10 received"

    def sample(node, command, timeout):
        if "addr show" in command:
            return {"leaf_4": "192.0.2.0/31", "spine_3": "192.0.2.1/31"}[node]
        assert node == "spine_3" and "-I eth3 192.0.2.0" in command
        return output

    problem.runtime = SimpleNamespace(exec=sample)
    monkeypatch.setattr(path_probes, "LINK_READS", 1)
    assert path_probes.link_detach_baseline(problem, params)[0]
    assert not path_probes.link_path_lost(problem, params)[0]
    output = ""
    assert not path_probes.link_path_lost(problem, params)[0]
    output = "10 packets transmitted, 0 received"
    assert path_probes.link_path_lost(problem, params)[0]


def test_host_local_probe_follows_the_injected_side_and_explicit_destination():
    path = resolve_probe_path("simple_bgp", {"host_name": "pc2"})
    assert (path.src_host, path.peer_host, path.dst_ip) == ("pc2", "pc1", "195.11.14.2")
    path = resolve_probe_path(
        "campus_lan",
        {
            "host_name": "pc_2_1_1_1",
            "observer_device": "web_server_0",
            "probe_dst_ip": "10.200.0.4",
        },
    )
    assert (path.src_host, path.peer_host, path.dst_ip) == (
        "web_server_0",
        "pc_1_1_1_1",
        "10.200.0.4",
    )
    assert path.http_name_url == "http://web0.local/"


@pytest.mark.parametrize(
    ("scenario", "host", "expected"),
    [
        ("enterprise_branch", "hq_srv", ("br1_corp_pc", "10.0.20.2")),
        ("enterprise_branch", "br2_corp_pc", ("br2_corp_pc", "10.0.20.2")),
        ("routeros_simple_bgp", "pc2", ("pc1", "200.1.1.2")),
    ],
)
def test_host_that_owns_the_destination_is_probed_from_another_host(
    scenario, host, expected
):
    path = resolve_probe_path(scenario, {"host_name": host})
    assert (path.src_host, path.dst_ip) == expected


def _clos_link(near: str, far: str):
    """A ``link_down`` on the ``near`` side of one dc_clos link, without a lab."""
    from nika.failures.rca.inventory import iter_link_termination_points, parse_endpoint
    from nika.failures.registry import create_failure

    failure = create_failure(["link_down"], "dc_clos", topo_size="s", offline=True)
    for _link, members in iter_link_termination_points(failure.net_env):
        ends = dict(parse_endpoint(str(member)) for member in members)
        if set(ends) == {near, far}:
            params = {"host_name": near, "intf_name": ends[near]}
            return failure, failure.resolve_params(params)
    raise AssertionError(f"no link between {near} and {far}")


def test_access_link_is_probed_from_its_end_host_on_either_side():
    for near, far in (("leaf_3", "client_3_1"), ("client_3_1", "leaf_3")):
        failure, params = _clos_link(near, far)
        assert link_probe_path(failure, params).src_host == "client_3_1"


@pytest.mark.parametrize(
    ("bound_echo", "lost"),
    [
        ("10 packets transmitted, 0 received, 100% packet loss", True),
        (None, False),
        # A ping that cannot send on the link says nothing about it.
        ("ping: SO_BINDTODEVICE eth1: No such device", False),
    ],
)
def test_redundant_link_is_observed_between_its_two_ends(monkeypatch, bound_echo, lost):
    from nika.failures.link_interface import path_probes

    monkeypatch.setattr(path_probes.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        path_probes, "direct_peer_probe", lambda *_args: ("eth1", "192.0.2.1")
    )
    failure, params = _clos_link("leaf_3", "spine_1")
    broken = False

    def ping(node, command, **_kwargs):
        # The spine is redundant: only echoes bound to the link can be lost.
        if broken and "-I eth1" in command and bound_echo:
            return bound_echo
        return "\n".join(f"icmp_seq={n} ttl=62 time=1 ms" for n in range(1, 11))

    failure.runtime = SimpleNamespace(exec=ping, backend="kathara")
    assert link_path_baseline(failure, params)[0]
    broken = True
    verified, evidence = link_path_lost(failure, params)
    assert verified is lost
    assert evidence["details"]["ends_cut"] is lost


def test_receiver_baseline_measures_the_decoded_campus_catalog():
    from nika.failures.registry import create_failure
    from nika.validation.symptom.custom import evaluate_custom_baseline

    name = "receiver_resource_contention"
    failure = create_failure([name], "campus_lan", topo_size="s", offline=True)
    params = failure.resolve_params({"host_name": "pc_2_1_1_1"})
    # Three curl summaries and the corresponding decoded file sizes.
    failure.runtime = Mock()
    failure.runtime.exec.side_effect = [
        "200 0.766776 3316097 0",
        "67108864",
        "200 0.848011 3316097 0",
        "67108864",
        "200 0.827919 3316097 0",
        "67108864",
    ]
    healthy, evidence = evaluate_custom_baseline(name, failure, params)
    assert healthy
    assert [s["decoded_bytes"] for s in evidence["downloads"]] == [64 * 1024**2] * 3
    host, command = failure.runtime.exec.call_args_list[0].args
    assert host == params.host_name
    assert "--compressed https://web0.local/packages/catalog.txt" in command


@pytest.mark.parametrize(
    "target_output", ["", f"{EXEC_TIMEOUT_MARKER} Command timed out after 12s"]
)
def test_blackhole_dropped_rejects_unmeasured_target_ping(target_output):
    from nika.failures.forwarding_encapsulation_policy.path_probes import (
        blackhole_dropped,
    )

    replies = "\n".join(
        f"64 bytes from 10.0.0.2: icmp_seq={i} ttl=64" for i in range(1, 11)
    )
    failure = SimpleNamespace(
        root_cause_name="static_route_blackhole",
        _audit_blackhole={
            "router": "r1",
            "network": "10.1.0.0/24",
            "src": "pc1",
            "dst": "10.1.0.10",
            "control_dst": "10.0.0.2",
        },
        runtime=SimpleNamespace(
            exec=lambda node, cmd, **kw: (
                target_output if "10.1.0.10" in cmd else replies
            )
        ),
    )
    ok, evidence = blackhole_dropped(failure, SimpleNamespace())
    assert not ok
    assert evidence["details"]["error"] == "probe_not_measured"

    # Measured 100% loss with reachable control succeeds.
    failure.runtime = SimpleNamespace(
        exec=lambda node, cmd, **kw: (
            "10 packets transmitted, 0 received, 100% packet loss"
            if "10.1.0.10" in cmd
            else replies
        )
    )
    ok, evidence = blackhole_dropped(failure, SimpleNamespace())
    assert ok
    assert evidence["details"]["control_ok"] is True


def test_mtu_probes_reject_unmeasured_df_pings_and_accept_measured_drop():
    from nika.failures.forwarding_encapsulation_policy.path_probes import (
        mtu_baseline,
        mtu_reduced,
    )

    failure = SimpleNamespace(
        root_cause_name="interface_mtu_mismatch",
        _audit_mtu={
            "src": "r1",
            "dst": "10.0.0.2",
            "probe": "forward_df",
            "before_bytes": 1500,
        },
        runtime=SimpleNamespace(exec=lambda node, cmd, **kw: ""),
    )
    ok, evidence = mtu_reduced(failure, SimpleNamespace())
    assert not ok
    assert evidence["details"]["error"] == "probe_not_measured"

    # Measured DF drop above 500 bytes (64 passes, 1472 drops -> binary search converges <= 750).
    def measured_mtu(node, cmd, **kw):
        import re

        m = re.search(r"-s (\d+)", cmd)
        size = int(m.group(1)) if m else 64
        if size <= 500:
            return "64 bytes from 10.0.0.2: icmp_seq=1 ttl=64\n2 packets transmitted, 2 received"
        return "2 packets transmitted, 0 received, 100% packet loss"

    failure.runtime = SimpleNamespace(exec=measured_mtu)
    ok, evidence = mtu_reduced(failure, SimpleNamespace())
    assert ok
    assert evidence["details"]["after_bytes"] <= 750

    # Baseline also reports probe_not_measured on empty/timed-out pings.
    from unittest.mock import patch

    failure.runtime = SimpleNamespace(
        exec=lambda node, cmd, **kw: (
            f"{EXEC_TIMEOUT_MARKER} Command timed out after 10s"
        )
    )
    with patch(
        "nika.failures.forwarding_encapsulation_policy.path_probes._mtu_ends",
        return_value={"src": "r1", "dst": "10.0.0.2", "probe": "forward_df"},
    ):
        ok, evidence = mtu_baseline(failure, SimpleNamespace())
    assert not ok
    assert evidence["error"] == "probe_not_measured"


def test_remove_probe_leftovers_shell_soundness(tmp_path):
    import subprocess

    from nika.validation.symptom.leftovers import _REMOVE, remove_probe_leftovers

    probe_dir = tmp_path / "tmp"
    proc_dir = tmp_path / "proc"
    probe_dir.mkdir()
    proc_dir.mkdir()
    (proc_dir / "123").mkdir()
    (proc_dir / "123" / "environ").write_text("PATH=/usr/bin\x00")

    def run_adapted(proc_glob: str) -> str:
        script = (
            _REMOVE.replace("/tmp/probe-*", f"{probe_dir}/probe-*")
            .replace("/proc/[0-9]*/environ", proc_glob)
            .replace("sleep 1", "true")
        )
        return subprocess.run(
            ["/bin/sh", "-c", script], capture_output=True, text=True, check=False
        ).stdout

    # 1. Clean readable /proc: file removed and grep exits 1 (no match).
    (probe_dir / "probe-a").write_text("x")
    assert "CLEAN" in run_adapted(f"{proc_dir}/[0-9]*/environ").split()
    assert not (probe_dir / "probe-a").exists()

    # 2. Mixed readable + unreadable (rc=2, e.g. non-root daemon EACCES) /proc entries -> CLEAN.
    unreadable_dir = proc_dir / "456" / "environ"
    unreadable_dir.mkdir(parents=True)
    assert "CLEAN" in run_adapted(f"{proc_dir}/[0-9]*/environ").split()
    unreadable_dir.rmdir()
    (proc_dir / "456").rmdir()

    # 3. All /proc entries fail grep (rc=2, scanned=0) or missing /proc -> NOT CLEAN.
    only_bad_proc = tmp_path / "bad_proc"
    (only_bad_proc / "789" / "environ").mkdir(parents=True)
    assert "CLEAN" not in run_adapted(f"{only_bad_proc}/[0-9]*/environ").split()
    assert "CLEAN" not in run_adapted(f"{tmp_path}/missing/[0-9]*/environ").split()

    # 4. Failed unlink (directory cannot be removed by rm -f): must NOT report CLEAN.
    (probe_dir / "probe-dir").mkdir()
    assert "CLEAN" not in run_adapted(f"{proc_dir}/[0-9]*/environ").split()
    (probe_dir / "probe-dir").rmdir()

    # 5. Active helper (grep exit status 0): must NOT report CLEAN.
    (proc_dir / "123" / "environ").write_text("PROBE_HELPER=1\x00")
    assert "CLEAN" not in run_adapted(f"{proc_dir}/[0-9]*/environ").split()

    # 5. Wrapper reports only nodes lacking CLEAN.
    rt = SimpleNamespace(
        list_nodes=lambda: ["n1", "n2"],
        exec=lambda node, cmd, timeout: "CLEAN\n" if node == "n1" else "",
    )
    assert remove_probe_leftovers(rt) == ["n2"]


def test_reply_size_falls_back_to_df_probe_when_oversized_frames_drop(monkeypatch):
    from nika.failures.forwarding_encapsulation_policy import path_probes

    ends = {"src": "br1_pc1", "dst": "10.1.1.1", "probe": "reply_size"}
    df_calls = Mock(return_value=504)
    monkeypatch.setattr(path_probes, "largest_df_packet", df_calls)

    # Normal reply_size reading returns directly without running the DF fallback.
    monkeypatch.setattr(path_probes, "largest_reply_packet", lambda *_a: 500)
    assert path_probes._largest_packet(object(), ends) == 500
    df_calls.assert_not_called()

    # Silent RX drop on a shared bridge falls back to DF binary search.
    monkeypatch.setattr(path_probes, "largest_reply_packet", lambda *_a: None)
    failure = SimpleNamespace(
        runtime=object(),
        root_cause_name="mtu_mismatch",
        _audit_mtu={**ends, "before_bytes": 1428},
    )
    verified, result = path_probes.mtu_reduced(failure, SimpleNamespace())
    assert verified is True
    assert result["details"]["after_bytes"] == 504
    df_calls.assert_called_once_with(failure.runtime, "br1_pc1", "10.1.1.1")

    # A dead link still fails when the DF fallback also returns None.
    monkeypatch.setattr(path_probes, "largest_df_packet", lambda *_a: None)
    verified, result = path_probes.mtu_reduced(failure, SimpleNamespace())
    assert verified is False
    assert result["details"]["after_bytes"] is None


def test_path_ping_retries_once_on_transient_zero_replies(monkeypatch) -> None:
    from nika.net_env.base import ProbePath
    from nika.validation.symptom import probe as symptom_probe

    sleeps: list[float] = []
    monkeypatch.setattr(symptom_probe.time, "sleep", sleeps.append)
    path = ProbePath(src_host="pc1", dst_ip="10.0.0.2")

    # Transient zero-reply burst recovers on the second attempt.
    outputs = iter(
        [
            "3 packets transmitted, 0 received, 100% packet loss",
            "64 bytes from 10.0.0.2: icmp_seq=1 ttl=62 time=0.8 ms\n3 packets transmitted, 3 received, 0% packet loss",
        ]
    )
    runtime = SimpleNamespace(exec=lambda *_a, **_kw: next(outputs))
    snap = symptom_probe.run_probe_snapshot(runtime, "path_ping", path)
    assert snap.ping_ok is True
    assert snap.extra["ping_received"] == 3
    assert snap.extra["reply_ttl"] == 62
    assert sleeps == [1.0]

    # Persistent failure retries once and stays False.
    sleeps.clear()
    dead_rt = SimpleNamespace(
        exec=lambda *_a, **_kw: "3 packets transmitted, 0 received, 100% packet loss"
    )
    dead_snap = symptom_probe.run_probe_snapshot(dead_rt, "path_ping", path)
    assert dead_snap.ping_ok is False
    assert dead_snap.extra["ping_received"] == 0
    assert sleeps == [1.0]
