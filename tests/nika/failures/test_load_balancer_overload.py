"""Oracle evidence, injection and recovery of the load balancer overload failure."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from nika.failures.service_networking.load_balancer import (
    _vip_recovered,
    _vip_slower_than_control,
)
from nika.failures.support.ab_helpers import AbSummary

pytestmark = pytest.mark.unit


def _probe(p50: float, p95: float, *, failed: int = 0) -> AbSummary:
    return AbSummary(
        complete_requests=60, failed_requests=failed, percentiles_ms={50: p50, 95: p95}
    )


@pytest.mark.parametrize(
    "vip,control,recovered",
    [
        # Some healthy backends wait behind a slow page (Nightly 49080285153).
        (_probe(11, 930), _probe(11, 13), True),
        (_probe(627, 1986), _probe(655, 1519), True),
        (_probe(1500, 4000), _probe(12, 15), False),
        (_probe(11, 20, failed=1), _probe(11, 13), False),
        (AbSummary(raw="timeout"), _probe(11, 13), False),
    ],
)
def test_vip_recovery_compares_median_with_concurrent_control(vip, control, recovered):
    assert _vip_recovered(vip, control) is recovered


def _paired(vip: list[tuple[str, float]], control: list[tuple[str, float]]) -> str:
    return "\n".join(
        f"{label} {code} {seconds}"
        for pair in zip(vip, control, strict=True)
        for label, (code, seconds) in zip(("vip", "control"), pair, strict=True)
    )


def test_one_control_timeout_does_not_void_vip_slowdown():
    # campus_lan l, release-engine Nightly 49499137911: the VIP median was 6x
    # the parallel path's, but one control request timed out.
    output = _paired(
        [("000", 10.0), ("200", 5.48), ("200", 5.89), ("200", 4.71), ("000", 10.0)],
        [("200", 0.40), ("200", 1.52), ("200", 0.98), ("200", 0.65), ("000", 10.0)],
    )
    assert _vip_slower_than_control(output)


def test_vip_close_to_control_or_failing_control_is_not_evidence():
    # Same trial, second attempt: the parallel web server was queueing too.
    slow_control = _paired(
        [("200", 1.84), ("200", 7.57), ("200", 2.80), ("200", 1.30), ("200", 2.36)],
        [("200", 2.57), ("200", 2.35), ("200", 2.16), ("200", 3.14), ("200", 2.98)],
    )
    assert not _vip_slower_than_control(slow_control)
    failing_control = _paired(
        [("000", 10.0)] * 5,
        [("000", 0.01), ("000", 0.01), ("000", 0.01), ("200", 0.01), ("200", 0.01)],
    )
    assert not _vip_slower_than_control(failing_control)


def test_overload_oracle_reads_counters_with_only_sleep_available(tmp_path):
    import subprocess

    from nika.failures.service_networking.load_balancer import LoadBalancerOverload

    problem = LoadBalancerOverload()
    params = problem.Params(host_name="lb", client_host="client")
    sockets, cpu = problem.oracle_playbook(params).steps[-2:]
    stat = tmp_path / "cpu.stat"
    stat.write_text("nr_periods 10\nnr_throttled 3\n")
    (tmp_path / "sockstat").write_text(
        "sockets: used 1805\nTCP: inuse 163 orphan 0 tw 41 alloc 853 mem 772\n"
    )

    def run(step, path, name):
        # The LB node runs commands in bash. Advance the counters during the
        # sample window. The throttled shell has no process budget for a
        # system-wide process listing.
        return subprocess.run(
            [
                "/bin/bash",
                "-c",
                "sleep() { printf 'nr_periods 40\\nnr_throttled 32\\n' > cpu.stat; }; "
                + step.args["command"].replace(path, name),
            ],
            cwd=tmp_path,
            env={"PATH": ""},
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    output = run(sockets, "/proc/net/sockstat", "sockstat")
    assert sockets.evidence and sockets.expect(output)
    assert not sockets.expect(output.replace("inuse 163", "inuse 99"))
    output = run(cpu, "/sys/fs/cgroup/cpu.stat", "cpu.stat")
    assert cpu.evidence and cpu.expect(output)
    assert not cpu.expect(output.replace("throttled 32", "throttled 4"))
    assert not cpu.expect(stat.read_text())


def test_lb_injection_and_recovery_only_change_quota_and_load(monkeypatch):
    from types import SimpleNamespace

    from nika.failures.service_networking import load_balancer as lb

    events: list[tuple] = []

    class Container:
        def top(self):
            return {
                "Titles": ["PID", "CMD"],
                "Processes": [
                    ["1", "/bin/sh"],
                    ["7", "nginx: master process nginx"],
                    ["8", "nginx: worker process"],
                ],
            }

    container = Container()
    runtime = SimpleNamespace(get_container=lambda host: container)
    nano = {"value": 500_000_000}
    monkeypatch.setattr(lb, "read_nano_cpus", lambda rt, host: nano["value"])
    monkeypatch.setattr(
        lb,
        "set_nano_cpus",
        lambda rt, host, v: (nano.update(value=v), events.append(("nano", v))),
    )
    monkeypatch.setattr(lb.time, "sleep", lambda s: None)

    problem = lb.LoadBalancerOverload()
    problem.runtime = runtime
    monkeypatch.setattr(problem, "_collect_baseline", lambda params: {})
    monkeypatch.setattr(
        problem,
        "_start_background_load",
        lambda params, hosts: events.append(("load", hosts)),
    )
    params = problem.Params(host_name="lb", client_host="client")

    problem.inject_fault(params)
    assert events == [("nano", 30_000_000), ("load", [params.load_client_hosts])]

    events.clear()
    monkeypatch.setattr(problem, "_stop_background_load", lambda hosts: None)
    monkeypatch.setattr(problem, "_worker_counts", lambda hosts: (0, 0))
    healthy = AbSummary(complete_requests=60, percentiles_ms={50: 10, 95: 12})
    monkeypatch.setattr(problem, "_run_ab", lambda *a, **k: healthy)
    monkeypatch.setattr(problem, "_cpu_ratio_of_quota", lambda *a, **k: 0.1)
    result = problem.recover_fault(params)
    assert events == [("nano", 500_000_000)]
    assert result["verified"] and result["details"]["quota_restored"]


def test_backend_oracle_checks_http_status_from_lb():
    from nika.failures.service_networking.load_balancer import LoadBalancerOverload

    problem = LoadBalancerOverload()
    params = problem.Params(
        host_name="lb",
        client_host="client",
        backend_probe_host="edge",
        backend_url="http://20.200.0.3:8080/status",
    )
    step = problem.oracle_playbook(params).steps[1]
    assert step.evidence
    assert step.args["host_name"] == params.backend_probe_host
    assert params.backend_url in step.args["command"]
    assert step.expect("backend 200 0.010")
    assert not step.expect("backend 503 0.010")
    assert not step.expect("backend 000 10.000")


def test_active_connections_count_only_established_vip_sockets():
    from nika.failures.service_networking.load_balancer import LoadBalancerOverload

    problem = LoadBalancerOverload()
    problem.runtime = MagicMock()
    header = "  sl  local_address rem_address   st tx_queue rx_queue\n"
    problem.runtime.exec.return_value = header + (
        "  0: 00000000:0050 00000000:0000 0A 0:0\n"
        "  1: 0100007F:0050 0200007F:8000 01 0:0\n"
        "  2: 0100007F:8000 0200007F:0050 01 0:0\n"
        "  3: 0100007F:0050 0200007F:8001 06 0:0\n"
    )
    assert problem._active_connections("lb") == 1
    host, command = problem.runtime.exec.call_args.args
    assert host == "lb" and "/proc/net/tcp" in command
    problem.runtime.exec.return_value = header
    assert problem._active_connections("lb") == 0
    for bad in ("", "[TIMEOUT]", "unreadable", header + "truncated"):
        problem.runtime.exec.return_value = bad
        assert problem._active_connections("lb") is None
    problem.runtime.exec.side_effect = TimeoutError
    assert problem._active_connections("lb") is None


def test_missing_connection_sample_remains_unknown_in_fault_evidence(monkeypatch):
    from nika.failures.service_networking import load_balancer as lb

    problem = lb.LoadBalancerOverload()
    params = problem.Params(host_name="lb", client_host="client")
    problem.runtime = MagicMock()
    problem.runtime.exec.return_value = "[TIMEOUT]"
    monkeypatch.setattr(lb, "read_nano_cpus", lambda *_: 30_000_000)
    monkeypatch.setattr(problem, "_nginx_running", lambda _: True)
    monkeypatch.setattr(problem, "_worker_counts", lambda _: (4, 4))
    problem._pinned_nano_cpus = 30_000_000
    result = problem.verify_fault(params)
    assert result["verified"]
    assert result["details"]["active_connections"] is None


def test_collect_baseline_samples_cpu_before_running_probes(monkeypatch):
    from types import SimpleNamespace

    from nika.failures.service_networking import load_balancer as lb

    order: list[str] = []
    quotas: dict[str, float] = {}
    problem = lb.LoadBalancerOverload()
    problem.runtime = object()
    params = problem.Params(host_name="load_balancer", client_host="pc_1_1_1_1")
    healthy = AbSummary(complete_requests=60, percentiles_ms={50: 8.0, 95: 12.0})

    def fake_cpu(host: str, *, quota_cpus: float, sample_sec: float) -> float:
        order.append(f"cpu:{host}")
        quotas[host] = quota_cpus
        return 0.15

    def fake_ab(host: str, url: str, **_kw) -> AbSummary:
        order.append(f"ab:{url}")
        return healthy

    def fake_http(_rt, host: str, url: str, **_kw):
        order.append(f"http:{host}:{url}")
        return SimpleNamespace(ok=True, time_total_s=0.01, raw="200")

    def fake_ping(*_a, **_kw):
        order.append("ping")
        return SimpleNamespace(rtt_avg_ms=1.0, loss_percent=0.0)

    monkeypatch.setattr(lb, "ensure_ab", lambda *_a: order.append("ensure_ab"))
    monkeypatch.setattr(problem, "_cpu_ratio_of_quota", fake_cpu)
    monkeypatch.setattr(problem, "_baseline_nginx_ratio", lambda _params: 0.05)
    monkeypatch.setattr(problem, "_run_ab", fake_ab)
    monkeypatch.setattr(lb, "http_download_stats", fake_http)
    monkeypatch.setattr(lb, "ping_stats", fake_ping)
    monkeypatch.setattr(problem, "_nginx_running", lambda _: True)
    monkeypatch.setattr(problem, "_active_connections", lambda _: 2)

    baseline = problem._collect_baseline(params)
    assert baseline["lb_cpu_ratio"] == 0.15
    assert baseline["nginx_cpu_ratio"] == 0.05
    assert quotas["load_balancer"] == pytest.approx(0.03)
    assert order[:2] == ["cpu:load_balancer", "cpu:backend_web_0"]
    assert order.index("cpu:load_balancer") < order.index("ensure_ab")
    assert order.index("cpu:load_balancer") < order.index(f"ab:{params.vip_url}")
    assert order.index("cpu:load_balancer") < order.index(
        f"http:{params.backend_probe_host}:{params.backend_url}"
    )
