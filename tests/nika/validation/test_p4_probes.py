"""Unit tests for P4 gateway and P4Runtime symptom probes."""

from __future__ import annotations

import ipaddress
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from nika.failures.forwarding_encapsulation_policy import p4_runtime_probes
from nika.net_env.p4_dc_gateway import symptom_probes as p4_gateway_probes
from nika.net_env.p4_dc_gateway.topology_model import (
    VIP_IP,
    VIP_PORT,
    build_gateway_fabric_model,
)

pytestmark = pytest.mark.unit


def test_gateway_p4_lb_flow_dip_uses_65536_xor_index() -> None:
    p4_path = (
        Path(__file__).resolve().parents[3]
        / "src/nika/net_env/p4_dc_gateway/gateway.p4"
    )
    source = p4_path.read_text(encoding="utf-8")
    assert "register<ipv4_t>(65536) lbFlowDip;" in source
    assert (
        "meta.lbFlowIndex = (bit<32>)(meta.srcPort ^ hdr.ipv4.srcAddr[15:0]);" in source
    )
    assert (
        "meta.lbFlowIndex = (bit<32>)(meta.dstPort ^ hdr.ipv4.dstAddr[15:0]);" in source
    )
    assert "hash(meta.lbFlowIndex" not in source


def test_lb_keepalive_marks_silent_reconnect_broken(tmp_path) -> None:
    assert "HTTPConnection(host, 80, timeout=20)" in p4_gateway_probes._LB_KEEPALIVE
    assert "conn.sock.getsockname()[1] != port" in p4_gateway_probes._LB_KEEPALIVE

    # Execute _LB_KEEPALIVE with a stubbed HTTPConnection that silently changes
    # its local port on the second request.
    status_path = tmp_path / "lb.status"

    class _Sock:
        def __init__(self, port: int) -> None:
            self._port = port

        def getsockname(self) -> tuple[str, int]:
            return ("192.0.2.11", self._port)

    class _Resp:
        def read(self) -> bytes:
            return b"ok"

    class _Conn:
        next_port = 40000

        def __init__(self, host: str, port: int, timeout: float = 0) -> None:
            assert timeout == 20
            self.sock: _Sock | None = None
            self._calls = 0

        def connect(self) -> None:
            _Conn.next_port += 1
            self.sock = _Sock(_Conn.next_port)

        def request(self, _method: str, _path: str) -> None:
            self._calls += 1
            if self._calls == 2:
                self.sock = _Sock(59999)

        def close(self) -> None:
            self.sock = None

        def getresponse(self) -> _Resp:
            return _Resp()

    fake_http = SimpleNamespace(HTTPConnection=_Conn)
    ns: dict = {}
    ticks = iter([0.0, 0.1, 0.2, 10.0])
    fake_time = SimpleNamespace(
        time=lambda: next(ticks),
        sleep=lambda _s: None,
    )
    fake_sys = SimpleNamespace(argv=["prog", VIP_IP, "1", str(status_path), "5", "1"])
    code = compile(p4_gateway_probes._LB_KEEPALIVE, "<keepalive>", "exec")
    original_import = __import__

    def _import(name, *args, **kwargs):
        if name == "http.client":
            return SimpleNamespace(client=fake_http)
        if name == "time":
            return fake_time
        if name == "sys":
            return fake_sys
        return original_import(name, *args, **kwargs)

    builtins_dict = (
        __builtins__ if isinstance(__builtins__, dict) else vars(__builtins__)
    )
    exec(code, {"__builtins__": {**builtins_dict, "__import__": _import}}, ns)
    data = json.loads(status_path.read_text(encoding="utf-8"))
    assert data["flows"] == {"40001": "broken"}


def test_lb_keepalive_publishes_initial_status_before_first_get_and_retries_connect(
    tmp_path,
) -> None:
    status_path = tmp_path / "lb-init.status"
    seen_before_get: list[dict] = []

    class _Sock:
        def __init__(self, port: int) -> None:
            self._port = port

        def getsockname(self) -> tuple[str, int]:
            return ("192.0.2.11", self._port)

    class _Resp:
        def read(self) -> bytes:
            return b"ok"

    class _Conn:
        attempts = 0

        def __init__(self, host: str, port: int, timeout: float = 0) -> None:
            self.sock: _Sock | None = None

        def connect(self) -> None:
            _Conn.attempts += 1
            if _Conn.attempts == 1:
                raise OSError("transient syn drop")
            self.sock = _Sock(41001)

        def close(self) -> None:
            self.sock = None

        def request(self, _method: str, _path: str) -> None:
            seen_before_get.append(json.loads(status_path.read_text(encoding="utf-8")))

        def getresponse(self) -> _Resp:
            return _Resp()

    fake_http = SimpleNamespace(HTTPConnection=_Conn)
    ticks = iter([10.0, 10.1, 20.0])
    fake_time = SimpleNamespace(time=lambda: next(ticks), sleep=lambda _s: None)
    fake_sys = SimpleNamespace(argv=["prog", VIP_IP, "1", str(status_path), "0.2", "5"])
    code = compile(p4_gateway_probes._LB_KEEPALIVE, "<keepalive-init>", "exec")
    original_import = __import__

    def _import(name, *args, **kwargs):
        if name == "http.client":
            return SimpleNamespace(client=fake_http)
        if name == "time":
            return fake_time
        if name == "sys":
            return fake_sys
        return original_import(name, *args, **kwargs)

    builtins_dict = (
        __builtins__ if isinstance(__builtins__, dict) else vars(__builtins__)
    )
    exec(code, {"__builtins__": {**builtins_dict, "__import__": _import}}, {})
    assert _Conn.attempts == 2
    assert seen_before_get == [{"opened": 10.0, "flows": {"41001": "alive"}}]


def test_lb_keepalive_connects_and_probes_concurrently(tmp_path) -> None:
    import threading

    status_path = tmp_path / "lb-parallel.status"
    connect_barrier = threading.Barrier(4, timeout=5)
    probe_barrier = threading.Barrier(4, timeout=5)
    port_lock = threading.Lock()

    class _Sock:
        def __init__(self, port: int) -> None:
            self._port = port

        def getsockname(self) -> tuple[str, int]:
            return ("192.0.2.11", self._port)

    class _Resp:
        def read(self) -> bytes:
            return b"ok"

    class _Conn:
        next_port = 42000

        def __init__(self, host: str, port: int, timeout: float = 0) -> None:
            self.sock: _Sock | None = None
            self.port = 0

        def connect(self) -> None:
            connect_barrier.wait()
            with port_lock:
                _Conn.next_port += 1
                self.port = _Conn.next_port
            self.sock = _Sock(self.port)

        def close(self) -> None:
            self.sock = None

        def request(self, _method: str, _path: str) -> None:
            probe_barrier.wait()
            if self.port == 42001:
                raise TimeoutError("timed out")

        def getresponse(self) -> _Resp:
            return _Resp()

    fake_http = SimpleNamespace(HTTPConnection=_Conn)
    ticks = iter([0.0, 0.1, 10.0])
    fake_time = SimpleNamespace(time=lambda: next(ticks), sleep=lambda _s: None)
    fake_sys = SimpleNamespace(argv=["prog", VIP_IP, "4", str(status_path), "5", "1"])
    code = compile(p4_gateway_probes._LB_KEEPALIVE, "<keepalive-parallel>", "exec")
    original_import = __import__

    def _import(name, *args, **kwargs):
        if name == "http.client":
            return SimpleNamespace(client=fake_http)
        if name == "time":
            return fake_time
        if name == "sys":
            return fake_sys
        return original_import(name, *args, **kwargs)

    builtins_dict = (
        __builtins__ if isinstance(__builtins__, dict) else vars(__builtins__)
    )
    exec(code, {"__builtins__": {**builtins_dict, "__import__": _import}}, {})
    data = json.loads(status_path.read_text(encoding="utf-8"))
    assert data["flows"] == {
        "42001": "broken",
        "42002": "alive",
        "42003": "alive",
        "42004": "alive",
    }


def _conn_table_reply(client_ip: str, ports: list[int]) -> dict:
    client_u32 = int(ipaddress.IPv4Address(client_ip))
    vip_u32 = int(ipaddress.IPv4Address(VIP_IP))
    return {
        "ok": True,
        "switch": "gateway_1",
        "tables": {
            "lb_conn_table": [
                {
                    "action": "set_lb_dip",
                    "match": {
                        "srcAddr": client_u32,
                        "dstAddr": vip_u32,
                        "protocol": 6,
                        "srcPort": port,
                        "dstPort": VIP_PORT,
                    },
                }
                for port in ports
            ]
        },
    }


def test_lb_race_baseline_requires_all_baseline_ports_pinned(monkeypatch) -> None:
    model = build_gateway_fabric_model("s")
    client = model.client_on_gateway("gateway_1")
    ports = list(range(41000, 41000 + p4_gateway_probes._LB_FLOWS))
    flows = {port: "alive" for port in ports}
    owners = {port: model.backend_pool[idx % 2].name for idx, port in enumerate(ports)}

    start_periods: list[float] = []

    def fake_start(_failure, _client, _count, _path, period, _duration):
        start_periods.append(period)
        return {"opened": 1.0, "flows": flows}

    monkeypatch.setattr(p4_gateway_probes, "_lb_start", fake_start)
    monkeypatch.setattr(
        p4_gateway_probes, "_lb_flows", lambda *_a, **_kw: {"flows": flows}
    )
    monkeypatch.setattr(p4_gateway_probes, "_lb_backends", lambda *_a, **_kw: owners)
    monkeypatch.setattr(p4_gateway_probes.time, "sleep", lambda _s: None)
    monkeypatch.setattr(p4_gateway_probes, "_LB_PIN_WAIT_SEC", 0.1)
    monkeypatch.setattr(p4_gateway_probes, "_LB_PIN_POLL_SEC", 0.0)

    from nika.net_env.p4_dc_gateway import l4_lb
    from nika.net_env.utils.kathara import p4_fabric

    monkeypatch.setattr(
        l4_lb,
        "learner_status",
        lambda *_a, **_kw: {"learned": 20, "insert_failures": 0},
    )

    # First check: 15 of 16 baseline ports pinned (even though learner reports 20) -> fail.
    monotonic_vals = iter([0.0, 0.05, 0.2])
    monkeypatch.setattr(
        p4_gateway_probes.time, "monotonic", lambda: next(monotonic_vals)
    )
    monkeypatch.setattr(
        p4_fabric,
        "run_manager",
        lambda *_a, **_kw: _conn_table_reply(client.ip, ports[:-1]),
    )
    failure = SimpleNamespace(net_env=SimpleNamespace(model=model), runtime=object())
    params = SimpleNamespace(host_name="gateway_1")

    ok, details = p4_gateway_probes.lb_race_baseline(failure, params)
    assert start_periods == [5]
    assert ok is False
    assert details["pinned"] == 15

    # Second check: first read has 15 pinned, retry sees all 16 -> pass.
    replies = iter(
        [
            _conn_table_reply(client.ip, ports[:-1]),
            _conn_table_reply(client.ip, ports),
        ]
    )
    monotonic_vals = iter([0.0, 0.05, 0.06])
    monkeypatch.setattr(
        p4_gateway_probes.time, "monotonic", lambda: next(monotonic_vals)
    )
    monkeypatch.setattr(p4_fabric, "run_manager", lambda *_a, **_kw: next(replies))

    ok, details = p4_gateway_probes.lb_race_baseline(failure, params)
    assert ok is True
    assert details["pinned"] == 16


def test_crossed_reading_quiet_probes_control_before_looping_traffic(
    monkeypatch,
) -> None:
    events: list[str] = []
    pair = {
        "sender": "client_1",
        "host": "service_1_1",
        "host_ip": "10.0.1.11",
        "victim_ip": "10.0.2.11",
        "control": "service_1_2",
        "control_ip": "10.0.1.12",
    }

    class _Runtime:
        def exec(self, host: str, cmd: str, timeout: float = 20.0) -> str:
            if "tcpdump" in cmd:
                events.append("tcpdump_start")
                return "capturing\n"
            if "grep -c" in cmd:
                events.append("tcpdump_stop")
                return "10\n"
            events.append("cleanup")
            return ""

    def fake_ping(_runtime, src: str, dst: str, count: int = 10):
        label = {
            pair["control_ip"]: "control_drain" if count == 1 else "control_ping",
            pair["victim_ip"]: "victim_ping",
            pair["host_ip"]: "host_ping",
        }[dst]
        events.append(label)
        loss = 0.0 if dst == pair["control_ip"] else 100.0
        return SimpleNamespace(
            loss_percent=loss, rtt_avg_ms=12.0 if loss == 0.0 else None
        )

    def fake_http(_runtime, _src: str, _url: str) -> bool:
        events.append("http")
        return False

    monkeypatch.setattr(p4_runtime_probes, "ping_stats", fake_ping)
    monkeypatch.setattr(p4_runtime_probes, "http_ok", fake_http)
    monkeypatch.setattr(p4_runtime_probes.time, "sleep", lambda _s: None)

    failure = SimpleNamespace(runtime=_Runtime(), _pair=pair)
    params = SimpleNamespace(host_name="leaf_1")

    reading = p4_runtime_probes._crossed_reading_quiet(failure, params)
    assert reading["control_loss_percent"] == 0.0
    assert reading["control_drain_timed_out"] is False
    assert reading["victim_loss_percent"] == 100.0
    assert reading["host_loss_percent"] == 100.0
    assert reading["http_ok"] == 0
    assert reading["victim_packets_at_host"] == 10
    assert events == [
        "control_drain",
        "control_ping",
        "tcpdump_start",
        "victim_ping",
        "tcpdump_stop",
        "cleanup",
        "host_ping",
        "http",
        "http",
        "http",
        "http",
    ]


def test_wait_for_control_drain_polls_until_rtt_settles_or_deadline(
    monkeypatch,
) -> None:
    samples = iter(
        [
            SimpleNamespace(loss_percent=100.0, rtt_avg_ms=None),
            SimpleNamespace(loss_percent=0.0, rtt_avg_ms=2400.0),
            SimpleNamespace(loss_percent=0.0, rtt_avg_ms=14.5),
        ]
    )
    sleeps: list[float] = []
    now = [0.0]

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        now[0] += sec

    monkeypatch.setattr(
        p4_runtime_probes, "ping_stats", lambda *_a, **_kw: next(samples)
    )
    monkeypatch.setattr(p4_runtime_probes.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(p4_runtime_probes.time, "sleep", fake_sleep)

    assert (
        p4_runtime_probes._wait_for_control_drain(object(), "service_1_2", "192.0.2.12")
        is True
    )
    assert len(sleeps) == 2

    # Stops cleanly at deadline when the control path is genuinely unreachable.
    now[0] = 0.0
    sleeps.clear()
    monkeypatch.setattr(
        p4_runtime_probes,
        "ping_stats",
        lambda *_a, **_kw: SimpleNamespace(loss_percent=100.0, rtt_avg_ms=None),
    )
    assert (
        p4_runtime_probes._wait_for_control_drain(object(), "service_1_2", "192.0.2.12")
        is False
    )
    assert now[0] >= p4_runtime_probes._CROSS_DRAIN_DEADLINE_SEC


def test_table_write_pauses_workload_during_capacity_probe_and_ping(
    monkeypatch,
) -> None:
    from contextlib import contextmanager

    events: list[str] = []

    @contextmanager
    def fake_paused(_runtime, _workload, settle_sec, *, hosts=None):
        events.append(f"pause:{settle_sec}:{','.join(hosts or [])}")
        try:
            yield
        finally:
            events.append("resume")

    monkeypatch.setattr(p4_runtime_probes, "paused_workload", fake_paused)
    monkeypatch.setattr(
        p4_runtime_probes, "endpoint_names", lambda _env: ["client_1", "service_1_1"]
    )
    monkeypatch.setattr(
        p4_runtime_probes,
        "load_intent",
        lambda _rt: {"pipeline": {"ipv4_lpm_size": 256}},
    )
    monkeypatch.setattr(
        p4_runtime_probes,
        "probe_table_capacity",
        lambda _rt, switch: events.append(f"probe:{switch}") or {"inserted": True},
    )
    monkeypatch.setattr(
        p4_runtime_probes,
        "_transit_ping",
        lambda _prob, _intent, switch: (
            events.append(f"ping:{switch}") or {"ok": True, "loss_percent": 0.0}
        ),
    )

    failure = SimpleNamespace(
        runtime=object(),
        net_env=SimpleNamespace(business_workload=lambda: "workload"),
    )
    params = SimpleNamespace(host_name="leaf_1")

    details = p4_runtime_probes._table_write(failure, params)
    assert details["switch"] == "leaf_1"
    assert details["capacity"] == 256
    assert details["forwarding"]["ok"] is True
    assert events == [
        f"pause:{p4_runtime_probes._QUIET_SETTLE_SEC}:client_1,service_1_1",
        "probe:leaf_1",
        "ping:leaf_1",
        "resume",
    ]


def test_syn_ends_prefers_control_service_on_different_switch() -> None:
    target = SimpleNamespace(
        name="service_1_1", ip="10.0.1.11", attached_switch="leaf_1"
    )
    same_switch = SimpleNamespace(
        name="service_1_2", ip="10.0.1.12", attached_switch="leaf_1"
    )
    other_switch = SimpleNamespace(
        name="service_2_1", ip="10.0.2.11", attached_switch="leaf_2"
    )
    params = SimpleNamespace(target_ip="10.0.1.11")

    # Prefer a service on a different switch even when a same-switch peer appears first.
    failure = SimpleNamespace(
        net_env=SimpleNamespace(
            model=SimpleNamespace(services=[same_switch, target, other_switch])
        )
    )
    assert p4_gateway_probes._syn_ends(failure, params) == {
        "target": "service_1_1",
        "control": "service_2_1",
    }

    # Fall back to another service on the same switch when no other switch exists.
    single_switch_failure = SimpleNamespace(
        net_env=SimpleNamespace(model=SimpleNamespace(services=[target, same_switch]))
    )
    assert p4_gateway_probes._syn_ends(single_switch_failure, params) == {
        "target": "service_1_1",
        "control": "service_1_2",
    }


@pytest.mark.parametrize(
    ("alive_count", "total_count", "expected"),
    [
        (16, 16, True),
        (15, 16, True),
        (14, 16, True),
        (13, 16, False),
        (15, 15, False),
    ],
)
def test_lb_race_control_alive_tolerance(
    monkeypatch, alive_count: int, total_count: int, expected: bool
) -> None:
    from nika.net_env.p4_dc_gateway import l4_lb

    trial_ports = list(range(42000, 42000 + p4_gateway_probes._LB_TRIAL_FLOWS))
    control_ports = list(range(41000, 41000 + total_count))
    trial_flows = {port: "broken" for port in trial_ports}
    control_flows = {
        port: ("alive" if idx < alive_count else "broken")
        for idx, port in enumerate(control_ports)
    }

    monkeypatch.setattr(
        p4_gateway_probes,
        "_lb_start",
        lambda *_a, **_kw: {
            "opened": 1.0,
            "flows": {port: "alive" for port in trial_ports},
        },
    )
    monkeypatch.setattr(
        p4_gateway_probes,
        "_lb_flows",
        lambda _p, _c, path: {
            "flows": (
                control_flows if path == p4_gateway_probes._LB_STATUS else trial_flows
            )
        },
    )
    monkeypatch.setattr(
        l4_lb,
        "routine_pool_update",
        lambda *_a, **_kw: {"ok": True, "time": 2.0},
    )
    monkeypatch.setattr(p4_gateway_probes.time, "sleep", lambda _s: None)

    failure = SimpleNamespace(
        runtime=object(),
        root_cause_name="lb_pending_connection_update_race",
        audit_state={
            "lb": {"client": "client_1", "gateway": "gateway_1", "device_id": 1}
        },
    )
    verified, result = p4_gateway_probes.lb_race(failure, SimpleNamespace())
    assert verified is expected
    assert result["details"]["control_alive"] == alive_count
    assert result["details"]["control_total"] == total_count
    assert result["details"]["control_ok"] is expected
