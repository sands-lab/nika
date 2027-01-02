"""Unit tests for the INT-MD report exporter and bounded collector retention."""

from __future__ import annotations

import json
import shlex
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest

from nika.net_env.p4_dc_gateway import collector
from nika.net_env.p4_dc_gateway.collector import compact_output, validate
from nika.net_env.p4_dc_gateway.hop_exporter import parse_report
from nika.service.kathara.telemetry_api import KatharaTelemetryAPI

pytestmark = pytest.mark.unit


def _report(hops: list[tuple[int, int, int, int, int]], *, m: int = 0, e: int = 0):
    """A sink report frame; ``hops`` lists (node, in, out, latency, depth), newest first."""
    stack = b"".join(
        struct.pack("!IHHII", node, ingress, egress, latency, depth)
        for node, ingress, egress, latency, depth in hops
    )
    words = 3 + len(stack) // 4
    ipv4 = bytearray(20)
    ipv4[0], ipv4[1], ipv4[9] = 0x45, 3, 253
    ipv4[4:6] = struct.pack("!H", 4242)
    ipv4[12:20] = bytes([192, 0, 2, 10, 10, 0, 1, 11])
    shim = bytes([0x18, words, 0, 6])
    md = bytes([0x20 | e << 2 | m << 1, 0, 4, 5]) + struct.pack(
        "!HHHH", 0xF000, 0, 0, 0
    )
    tcp = struct.pack("!HH", 23456, 80)
    return bytes(12) + b"\x88\xb5" + bytes(ipv4) + shim + md + stack + tcp


def test_exporter_decodes_the_stack_in_path_order():
    trace = parse_report(
        _report([(3, 1, 2, 5000, 7), (2, 2, 3, 4000, 0), (1, 1, 2, 3000, 64)], m=1)
    )
    assert [hop["switch_id"] for hop in trace["hop_sequence"]] == [1, 2, 3]
    assert trace["hop_sequence"][0] == dict(
        switch_id=1, ingress_port=1, egress_port=2, hop_latency=3000, queue_occupancy=64
    )
    assert (trace["m"], trace["e"], trace["ecn"], trace["packet_id"]) == (
        1,
        0,
        3,
        "4242",
    )
    assert (trace["src_port"], trace["dst_port"], trace["protocol"]) == (23456, 80, 6)
    assert parse_report(_report([])[:-20]) is None


def test_collector_keeps_valid_traces_only():
    trace = parse_report(_report([(1, 1, 2, 3000, 1)], e=1))
    trace["packet_timestamp"] = 1
    for hop in trace["hop_sequence"]:
        hop.update(switch="gateway_1", sink=False)
    record = validate(trace)
    assert record["trace_complete"] is False and record["e"] == 1
    assert validate(dict(trace, m=2)) is None
    bad_hop = dict(trace["hop_sequence"][0], queue_occupancy=65)
    assert validate(dict(trace, hop_sequence=[bad_hop])) is None
    assert validate(dict(trace, hop_sequence=[bad_hop] * 33)) is None


def test_metrics_export_bounded_prometheus_series(tmp_path: Path) -> None:
    from prometheus_client.parser import text_string_to_metric_families

    def record(hops, **flags):
        trace = parse_report(_report(hops, **flags))
        trace["packet_timestamp"] = 1
        for hop in trace["hop_sequence"]:
            hop.update(switch=f"s{hop['switch_id']}", sink=hop["switch_id"] == 3)
        return validate(trace)

    metrics = collector.Metrics(tmp_path / "int.prom")
    metrics.observe(record([(3, 1, 2, 5000, 7), (1, 1, 2, 300_000, 40)]), "s3")
    metrics.observe(record([(3, 1, 2, 7000, 0)], m=1), "s3")
    # The sink set E and added no hop, so only its name identifies it.
    metrics.observe(record([(1, 1, 2, 9000, 1)], e=1), "s3")
    metrics.write()
    samples = {
        (sample.name, tuple(sorted(sample.labels.items()))): sample.value
        for family in text_string_to_metric_families(metrics.path.read_text())
        for sample in family.samples
    }
    sink = (("switch", "s3"),)
    assert samples[("int_traces_total", sink)] == 3
    assert samples[("int_complete_traces_total", sink)] == 1
    assert samples[("int_m_flag_traces_total", sink)] == 1
    assert samples[("int_e_flag_traces_total", sink)] == 1
    port = (("port", "2"), ("switch", "s1"))
    assert samples[("int_hop_latency_nanoseconds_count", port)] == 2
    assert samples[("int_hop_latency_nanoseconds_sum", port)] == 309_000
    le = (("le", "250000"), ("port", "2"), ("switch", "s1"))
    assert samples[("int_hop_latency_nanoseconds_bucket", le)] == 1
    le = (("le", "32"), ("port", "2"), ("switch", "s1"))
    assert samples[("int_queue_occupancy_packets_bucket", le)] == 1
    # No series is keyed by flow, packet, or address.
    assert {name for name, _ in samples} and not any(
        key in {"flow_id", "packet_id", "src", "dst"}
        for _, labels in samples
        for key, _ in labels
    )


def test_compact_output_keeps_trailing_window(tmp_path: Path) -> None:
    path = tmp_path / "int_reports.jsonl"
    path.write_text("a\n" + ("b" * 100) + "\nc\n", encoding="utf-8")
    compact_output(path, max_bytes=20, keep_bytes=20)
    text = path.read_text(encoding="utf-8")
    assert text.endswith("c\n")
    assert "a\n" not in text


@pytest.fixture
def api(tmp_path, monkeypatch):
    api = KatharaTelemetryAPI.__new__(KatharaTelemetryAPI)

    def query(host, command, timeout):
        assert host == "collector"
        args = shlex.split(command)
        args[:2] = [sys.executable, collector.__file__]
        args[args.index("--output") + 1] = str(tmp_path / "int_reports.jsonl")
        return subprocess.check_output(args, text=True)

    monkeypatch.setattr(api, "exec_cmd", query)
    return api


def _trace(*hops: dict, ecn: int = 0) -> dict:
    return {"ecn": ecn, "dst": "10.0.1.11", "hop_sequence": list(hops)}


def test_history_bounds_and_query_across_incident(tmp_path, api):
    history = collector.History(tmp_path)
    epoch = int(time.time()) // 10 * 10 - 1800
    hop = {
        "switch_id": 1,
        "switch": "gateway_1",
        "egress_port": 2,
        "hop_latency": 1000,
        "queue_occupancy": 1,
    }
    marked = _trace(dict(hop, hop_latency=8000, queue_occupancy=64), ecn=3)
    upstream_ce = _trace(dict(hop, hop_latency=64000, queue_occupancy=2), ecn=3)
    for second in range(1801):
        counts = (
            [(_trace(hop), 10)] if second < 1200 else [(marked, 480), (upstream_ce, 20)]
        )
        for trace, count in counts:
            for _ in range(count):
                history.observe(trace, epoch + second)
    history.flush()
    assert len(history.ports) == 1
    files = list(tmp_path.glob("*.jsonl"))
    assert len(list(tmp_path.iterdir())) == collector.HISTORY_SLOTS
    assert len(files) == collector.HISTORY_SLOTS
    assert sum(p.stat().st_size for p in files) < 512 * collector.HISTORY_SLOTS

    def read(start, end):
        return api.int_query_telemetry(
            str(epoch + start), str(epoch + end), summary=True
        )

    baseline, onset = read(1190, 1200)
    assert baseline["switch"] == onset["switch"] == "gateway_1"
    assert baseline["ce_reports"] == 0 and baseline["report_count"] == 100
    assert onset["report_count"] == onset["ce_reports"] == 5000
    assert onset["queue_occupancy_min"] == 2 and onset["queue_occupancy_max"] == 64
    assert onset["queue_occupancy_avg"] == (480 * 64 + 20 * 2) / 500
    assert 8000 <= onset["hop_latency_p95_upper"] < onset["hop_latency_max"] == 64000
    assert read(1800, 1800)[0]["ce_reports"] == 500
    assert read(0, 899) == []


def test_path_counts_sum_traces_per_egress_port(tmp_path, api):
    history = collector.History(tmp_path)
    hop = dict(switch_id=1, switch="switch_1", hop_latency=1000, queue_occupancy=1)
    now = int(time.time())
    for port, count in ((1, 3), (2, 1)):
        for _ in range(count):
            history.observe(_trace(dict(hop, egress_port=port)), now)
    history.flush()

    def read(switch):
        rows = api.int_query_telemetry("-180", summary=True, path_switch_id=switch)
        return sorted(rows, key=lambda row: row["egress_port"])

    assert read(1) == [
        dict(switch_id=1, switch="switch_1", egress_port=1, with_sink=3),
        dict(switch_id=1, switch="switch_1", egress_port=2, with_sink=1),
    ]
    assert read(2) == []
    by_name = api.int_query_telemetry("-180", summary=True, egress_switch="switch_1")
    assert sorted(by_name, key=lambda row: row["egress_port"]) == read(1)
    assert api.int_query_telemetry("-180", summary=True, egress_switch="1") == []
    with pytest.raises(ValueError, match="summary=true"):
        api.int_query_telemetry("-180", path_switch_id=1)
    with pytest.raises(ValueError, match="either"):
        api.int_query_telemetry(
            "-180", summary=True, path_switch_id=1, egress_switch="switch_1"
        )
    with pytest.raises(ValueError, match="trace mode"):
        api.int_query_telemetry("-180", summary=True, packet_id="1")


def test_filtered_raw_page_finds_records_beyond_ten_thousand_updates(tmp_path):
    path = tmp_path / "int_reports.jsonl"
    row = dict(
        flow_id="baseline",
        packet_id="1",
        packet_timestamp=1,
        trace_complete=True,
        hop_sequence=[{}],
    )
    with path.open("w") as handle:
        print(json.dumps(row), file=handle)
        for i in range(10001):
            print(
                json.dumps(dict(row, flow_id="incident", packet_id=str(i))), file=handle
            )
        handle.write('{"torn":\n{"partial":')
    assert list(
        collector.query_page(path, 0, 2, 1, 0, filters={"flow_id": "baseline"})
    ) == [row]


def test_history_caps_distinct_ports(tmp_path):
    history = collector.History(tmp_path)
    for port in range(collector.MAX_PORTS + 1):
        hop = dict(
            switch_id=port,
            switch=f"switch_{port}",
            egress_port=1,
            hop_latency=1000,
            queue_occupancy=1,
        )
        history.observe(_trace(hop), 1000)
    history.flush()
    assert len(history.ports) == collector.MAX_PORTS
    assert sum(p.stat().st_size for p in tmp_path.iterdir()) < 512 * 1024
