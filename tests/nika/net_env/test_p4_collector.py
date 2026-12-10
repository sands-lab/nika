"""Unit tests for bounded INT collector retention."""

from __future__ import annotations

from pathlib import Path

import pytest

from nika.net_env.p4_dc_gateway.collector import TraceBuffer, compact_output

pytestmark = pytest.mark.unit


def _hop(
    flow: str, packet: str, *, sink: bool = False, switch_id: int = 1, ts: int = 1_000
) -> dict:
    return {
        "flow_id": flow,
        "packet_id": packet,
        "packet_timestamp": ts,
        "src": "192.0.2.10",
        "dst": "10.0.1.11",
        "protocol": 6,
        "src_port": 20000,
        "dst_port": 80,
        "switch_id": switch_id,
        "sink": sink,
    }


def test_every_hop_persists_current_trace() -> None:
    traces = TraceBuffer(lambda seq: None)
    partial = traces.append(_hop("f", "1"), 0)
    assert partial["sink_seen"] is False
    assert partial["trace_complete"] is False
    full = traces.append(_hop("f", "1", sink=True, switch_id=2, ts=2_000), 0)
    assert full["trace_complete"] is True
    assert [hop["switch_id"] for hop in full["hop_sequence"]] == [1, 2]


def test_late_hops_merge_after_sink_until_expiry() -> None:
    traces = TraceBuffer(lambda seq: None)
    traces.append(
        _hop("f", "1", sink=True, switch_id=2, ts=2_000),
        now=0.0,
    )
    late = traces.append(_hop("f", "1", switch_id=1, ts=1_000), now=5.0)
    assert [hop["switch_id"] for hop in late["hop_sequence"]] == [1, 2]
    assert late["trace_complete"] is True
    traces.append(_hop("g", "1"), now=11.0)
    assert ("f", "1") not in traces.traces


def test_oldest_trace_dropped_when_full() -> None:
    traces = TraceBuffer(lambda seq: None)
    traces.max_traces = 2
    for index in range(3):
        traces.append(_hop("f", str(index)), 0)
    assert set(traces.traces) == {("f", "1"), ("f", "2")}


def test_hop_cap_flushes_and_drops_key() -> None:
    traces = TraceBuffer(lambda seq: None)
    traces.max_hops = 2
    traces.append(_hop("f", "1"), 0)
    record = traces.append(_hop("f", "1", switch_id=2), 0)
    assert len(record["hop_sequence"]) == 2
    assert traces.traces == {}


def test_compact_output_keeps_trailing_window(tmp_path: Path) -> None:
    path = tmp_path / "int_reports.jsonl"
    path.write_text("a\n" + ("b" * 100) + "\nc\n", encoding="utf-8")
    compact_output(path, max_bytes=20, keep_bytes=20)
    text = path.read_text(encoding="utf-8")
    assert text.endswith("c\n")
    assert "a\n" not in text


@pytest.mark.parametrize("encapsulated", [True, False], ids=["transit", "sink"])
def test_egress_mirror_decodes_switch_measurements(encapsulated):
    import struct
    from nika.net_env.p4_dc_gateway.hop_exporter import parse_packet

    ipv4 = bytearray(20)
    ipv4[0], ipv4[1], ipv4[9] = 0x45, 3, 253 if encapsulated else 6
    frame = (
        bytes(12)
        + b"\x88\xb5"
        + struct.pack("!HHBB", 3, 7, 0xC1, 61)
        + (2**32 + 5).to_bytes(6, "big")
        + ipv4
        + (b"\x01\xc0\x06" + bytes(4) if encapsulated else b"")
        + struct.pack("!HH", 23456, 80)
    )
    hop = parse_packet(frame)
    assert (hop["queue_occupancy"], hop["hop_latency"]) == (61, (2**32 + 5) * 1000)
    assert (hop["ingress_port"], hop["egress_port"], hop["ecn"]) == (3, 7, 3)
    assert (hop["m"], hop["e"], hop["ecn_marked"]) == (1, 1, True)
    assert (hop["src_port"], hop["dst_port"], hop["protocol"]) == (23456, 80, 6)


def test_history_bounds_and_query_across_incident(tmp_path, monkeypatch):
    import shlex
    from nika.net_env.p4_dc_gateway import collector
    from nika.service.kathara.telemetry_api import KatharaTelemetryAPI

    history = collector.History(tmp_path)
    import time

    epoch = int(time.time()) // 10 * 10 - 1800
    hop = {
        "switch_id": 1,
        "egress_port": 2,
        "ecn": 0,
        "ecn_marked": False,
        "hop_latency": 1000,
        "queue_occupancy": 1,
    }
    for second in range(1801):
        if second == 1200:
            hop.update(ecn=3, ecn_marked=True, hop_latency=8000, queue_occupancy=64)
        for _ in range(500 if second >= 1200 else 10):
            history.observe(hop, epoch + second)
    history.flush()
    assert len(history.ports) == 1
    assert len(next(iter(history.ports.values())).histogram) == 49
    files = list(tmp_path.glob("*.jsonl"))
    assert len(list(tmp_path.iterdir())) == collector.HISTORY_SLOTS * 2
    assert len(files) == collector.HISTORY_SLOTS
    assert sum(p.stat().st_size for p in files) < 512 * collector.HISTORY_SLOTS

    api = KatharaTelemetryAPI.__new__(KatharaTelemetryAPI)

    def query(host, command, timeout):
        assert host == "collector"
        import subprocess

        command = command.replace(
            "/collector.py", shlex.quote(collector.__file__)
        ).replace(
            "/var/lib/int-collector/int_reports.jsonl",
            str(tmp_path / "int_reports.jsonl"),
        )
        return subprocess.check_output(["sh", "-c", command], text=True)

    monkeypatch.setattr(api, "exec_cmd", query)

    def read(start, end):
        return api.int_query_telemetry(
            str(epoch + start), str(epoch + end), summary=True
        )

    baseline, onset = read(1190, 1200)
    assert baseline["ce_reports"] == 0 and baseline["report_count"] == 100
    assert onset["ce_reports"] == onset["ecn_marks"] == onset["report_count"] == 5000
    assert onset["queue_occupancy_avg"] == 64 and onset["hop_latency_p95_upper"] == 8000
    assert read(1800, 1800)[0]["ce_reports"] == 500
    assert read(0, 899) == []


def test_path_history_counts_finalized_traces_once(tmp_path):
    from nika.net_env.p4_dc_gateway import collector
    import json
    import time

    history = collector.History(tmp_path)
    timestamp = int(time.time())
    history.advance(timestamp)
    traces = TraceBuffer(history.record_path)
    for pid, switch, sink in [("1", 2, True), ("1", 1, False), ("2", 1, False)]:
        hop = _hop("f", pid, sink=sink, switch_id=switch, ts=switch)
        hop.update(egress_port=1)
        traces.append(hop, 0)
    traces.expire(11)
    history.flush()
    (path,) = tmp_path.glob("*.paths")
    _, rows = json.loads(path.read_text())
    assert sorted(rows) == [[1, 1, "10.0.1.11", 1, 1], [2, 1, "10.0.1.11", 1, 0]]
    assert traces.buffered_hops == len(traces.deadlines) == 0


def test_buffer_bounds_under_flow_churn():

    traces = TraceBuffer(lambda sequence: None, max_traces=64, max_buffered_hops=100)
    for packet in range(5000):
        for switch in range(3):
            traces.append(
                _hop("f", str(packet), switch_id=switch, sink=switch == 2), packet / 500
            )
        assert traces.buffered_hops <= 100
        assert len(traces.deadlines) == len(traces.traces) <= 64
    traces.expire(100)
    assert traces.buffered_hops == 0


def test_filtered_raw_page_finds_records_beyond_ten_thousand_updates(tmp_path):
    import json
    from nika.net_env.p4_dc_gateway.collector import query_page

    path = tmp_path / "int_reports.jsonl"
    row = dict(
        flow_id="baseline", packet_id="1", packet_timestamp=1, trace_complete=True
    )
    with path.open("w") as handle:
        print(json.dumps(row), file=handle)
        for i in range(10001):
            print(
                json.dumps(dict(row, flow_id="incident", packet_id=str(i))), file=handle
            )
        handle.write('{"partial":')
    assert query_page(path, 0, 2, 1, 0, filters={"flow_id": "baseline"}) == [row]


def test_history_caps_distinct_ports_and_destinations(tmp_path):
    from nika.net_env.p4_dc_gateway import collector

    history = collector.History(tmp_path)
    for port in range(collector.MAX_PORTS + 1):
        hop = dict(
            switch_id=port,
            egress_port=1,
            ecn=0,
            hop_latency=1000,
            queue_occupancy=1,
            sink=True,
        )
        history.observe(hop, 1000)
        for destination in range(17):
            hop["dst"] = f"10.0.0.{destination}"
            history.record_path([hop])
    history.flush()
    assert len(history.ports) == collector.MAX_PORTS
    assert len(history.paths) == collector.MAX_PORTS * 16
    assert sum(p.stat().st_size for p in tmp_path.iterdir()) < 512 * 1024
