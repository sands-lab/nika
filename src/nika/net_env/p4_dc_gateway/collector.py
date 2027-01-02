#!/usr/bin/env python3
"""Collect JSON INT-MD packet traces over UDP and keep bounded history."""

from __future__ import annotations

import argparse
import json
import mmap
import shutil
import socket
import time
from itertools import islice
from pathlib import Path

# Bound traces and the on-disk window so flood-rate INT cannot OOM the 256 MiB
# collector cgroup (JSONL page cache counts toward the limit).
MAX_HOPS = 32
MAX_DATAGRAM = 8192
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
KEEP_OUTPUT_BYTES = 16 * 1024 * 1024


# Each file holds one ten-second interval. The largest gateway topology has
# fewer than 512 directed switch ports. One extra slot covers bucket alignment.
BUCKET_SECONDS = 10
HISTORY_SLOTS = 91
MAX_PORTS = 512


class PortStats:
    def __init__(self):
        self.count = self.ce = self.latency_sum = self.depth_sum = 0
        self.depth_min = self.latency_min = None
        self.depth_max = self.latency_max = 0
        self.histogram = [0] * 49  # by microseconds of hop latency

    def observe(self, latency, depth, ce):
        self.count += 1
        self.ce += ce
        self.latency_sum += latency
        self.depth_sum += depth
        self.latency_min = (
            latency if self.latency_min is None else min(self.latency_min, latency)
        )
        self.depth_min = depth if self.depth_min is None else min(self.depth_min, depth)
        self.latency_max = max(self.latency_max, latency)
        self.depth_max = max(self.depth_max, depth)
        self.histogram[(latency // 1000).bit_length()] += 1

    def summary(self):
        cumulative = 0
        p95_index = 0
        for index, count in enumerate(self.histogram):
            p95_index = index
            cumulative += count
            if cumulative * 100 >= self.count * 95:
                break
        return dict(
            report_count=self.count,
            ce_reports=self.ce,
            hop_latency_min=self.latency_min,
            hop_latency_avg=self.latency_sum / self.count,
            hop_latency_max=self.latency_max,
            hop_latency_p95_upper=min(self.latency_max, (1 << p95_index) * 1000 - 1),
            queue_occupancy_min=self.depth_min,
            queue_occupancy_avg=self.depth_sum / self.count,
            queue_occupancy_max=self.depth_max,
        )


class History:
    def __init__(self, directory):
        self.directory = directory
        self.bucket = None
        self.ports = {}
        self.last_write = None
        self.dirty = False

    def advance(self, second):
        bucket = second // BUCKET_SECONDS
        if bucket != self.bucket:
            self.flush()
            self.ports.clear()
            self.bucket = bucket

    def observe(self, trace, second):
        self.advance(second)
        for hop in trace["hop_sequence"]:
            key = hop["switch_id"], hop["switch"], hop["egress_port"]
            if key not in self.ports:
                if len(self.ports) >= MAX_PORTS:
                    continue
                self.ports[key] = PortStats()
            self.ports[key].observe(
                hop["hop_latency"], hop["queue_occupancy"], trace["ecn"] == 3
            )
        self.dirty = True
        if second != self.last_write:
            self.flush()
            self.last_write = second

    def flush(self):
        if not self.dirty or self.bucket is None:
            return
        slot = self.directory / f"int-history-{self.bucket % HISTORY_SLOTS}.jsonl"
        tmp = slot.with_suffix(".tmp")
        start = self.bucket * BUCKET_SECONDS * 10**9
        with tmp.open("w") as handle:
            for (switch_id, switch, port), stats in sorted(self.ports.items()):
                row = dict(
                    bucket_start_ns=start,
                    bucket_end_ns=start + BUCKET_SECONDS * 10**9,
                    switch_id=switch_id,
                    switch=switch,
                    egress_port=port,
                    **stats.summary(),
                )
                handle.write(json.dumps(row, separators=(",", ":")) + "\n")
        tmp.replace(slot)
        self.dirty = False


# Prometheus histogram bounds. BMv2 hop latency ranges from about 0.1 ms to a
# few hundred milliseconds; the virtual queue holds at most 64 packets.
LATENCY_BOUNDS_NS = (
    100_000,
    250_000,
    500_000,
    1_000_000,
    2_500_000,
    5_000_000,
    10_000_000,
    25_000_000,
    50_000_000,
    100_000_000,
    250_000_000,
)
QUEUE_BOUNDS = (0, 1, 2, 4, 8, 16, 32, 64)


class Histogram:
    def __init__(self, bounds):
        self.bounds = bounds
        self.buckets = [0] * len(bounds)
        self.count = self.total = 0

    def observe(self, value):
        self.count += 1
        self.total += value
        for index, bound in enumerate(self.bounds):
            if value <= bound:
                self.buckets[index] += 1
                break

    def lines(self, name, labels):
        cumulative = 0
        for bound, count in zip(self.bounds, self.buckets, strict=True):
            cumulative += count
            yield f'{name}_bucket{{{labels},le="{bound}"}} {cumulative}'
        yield f'{name}_bucket{{{labels},le="+Inf"}} {self.count}'
        yield f"{name}_sum{{{labels}}} {self.total}"
        yield f"{name}_count{{{labels}}} {self.count}"


def _label(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


class Metrics:
    """Cumulative per-port hop and per-sink trace counters in Prometheus text."""

    TRACES = (
        ("int_traces_total", "INT packet traces exported by the sink switch."),
        (
            "int_complete_traces_total",
            "INT traces in which every switch added its hop metadata.",
        ),
        (
            "int_m_flag_traces_total",
            "INT traces with the M flag: a switch had no INT MTU room for its hop.",
        ),
        (
            "int_e_flag_traces_total",
            "INT traces with the E flag: the hop budget ran out before a switch.",
        ),
    )

    def __init__(self, path):
        self.path = path
        self.ports = {}
        self.sinks = {}
        self.dirty = True

    def observe(self, trace, sink):
        self.dirty = True
        for hop in trace["hop_sequence"]:
            key = hop["switch"], hop["egress_port"]
            if key not in self.ports:
                if len(self.ports) >= MAX_PORTS:
                    continue
                self.ports[key] = (
                    Histogram(LATENCY_BOUNDS_NS),
                    Histogram(QUEUE_BOUNDS),
                )
            latency, queue = self.ports[key]
            latency.observe(hop["hop_latency"])
            queue.observe(hop["queue_occupancy"])
        if sink not in self.sinks:
            if len(self.sinks) >= MAX_PORTS:
                return
            self.sinks[sink] = [0, 0, 0, 0]
        counts = self.sinks[sink]
        counts[0] += 1
        counts[1] += trace["trace_complete"]
        counts[2] += trace["m"]
        counts[3] += trace["e"]

    def text(self):
        lines = []
        for index, (name, help_text) in enumerate(self.TRACES):
            lines += [f"# HELP {name} {help_text}", f"# TYPE {name} counter"]
            for sink, counts in sorted(self.sinks.items()):
                lines.append(f'{name}{{switch="{_label(sink)}"}} {counts[index]}')
        for position, name, help_text in (
            (
                0,
                "int_hop_latency_nanoseconds",
                "INT hop latency reported by a switch, by egress port.",
            ),
            (
                1,
                "int_queue_occupancy_packets",
                "INT queue occupancy reported by a switch, by egress port.",
            ),
        ):
            lines += [f"# HELP {name} {help_text}", f"# TYPE {name} histogram"]
            for (switch, port), histograms in sorted(self.ports.items()):
                labels = f'switch="{_label(switch)}",port="{port}"'
                lines += histograms[position].lines(name, labels)
        return "\n".join(lines) + "\n"

    def write(self):
        """Replace the textfile atomically; node_exporter reads only ``*.prom``."""
        if not self.dirty:
            return
        tmp = self.path.with_name(f".{self.path.name}.tmp")
        tmp.write_text(self.text())
        tmp.replace(self.path)
        self.dirty = False


def retained_buckets(start, end):
    current = int(time.time()) // BUCKET_SECONDS
    newest = min(current, end // (BUCKET_SECONDS * 10**9))
    oldest = max(current - HISTORY_SLOTS + 1, start // (BUCKET_SECONDS * 10**9))
    return range(newest, oldest - 1, -1)


def path_rows(directory, start, end, switch):
    """Count traces per egress port of a switch given by P4Runtime ID or name."""
    field = "switch_id" if isinstance(switch, int) else "switch"
    ports = {}
    for row in history_rows(directory, start, end):
        if row[field] == switch:
            key = row["egress_port"]
            counts = ports.setdefault(key, [row["switch_id"], row["switch"], 0])
            counts[2] += row["report_count"]
    for port, (sid, name, count) in sorted(ports.items()):
        yield dict(switch_id=sid, switch=name, egress_port=port, with_sink=count)


def history_rows(directory, start, end):
    for bucket in retained_buckets(start, end):
        path = directory / f"int-history-{bucket % HISTORY_SLOTS}.jsonl"
        try:
            with path.open() as handle:
                for line in handle:
                    row = json.loads(line)
                    if row["bucket_start_ns"] != bucket * BUCKET_SECONDS * 10**9:
                        continue
                    yield row
        except FileNotFoundError:
            continue


def trace_rows(output, start, end, filters):
    """Scan newest traces first. Atomic compaction keeps the opened inode stable."""
    if not output.exists():
        return
    with output.open("rb") as handle:
        size = handle.seek(0, 2)
        if not size:
            return
        with mmap.mmap(handle.fileno(), size, access=mmap.ACCESS_READ) as data:
            stop = data.rfind(b"\n")
            while stop > 0:
                first = data.rfind(b"\n", 0, stop) + 1
                line = data[first:stop]
                stop = first - 1
                try:
                    row = json.loads(line)
                except ValueError:
                    # A collector restart can leave a torn append in the log.
                    continue
                if not start <= row["packet_timestamp"] <= end:
                    continue
                if all(str(row.get(k)) == str(v) for k, v in filters.items()):
                    yield row


def query_page(
    output, start, end, limit, offset, summary=False, filters=None, path_switch=None
):
    if path_switch is not None:
        rows = path_rows(output.parent, start, end, path_switch)
    elif summary:
        rows = history_rows(output.parent, start, end)
    else:
        rows = trace_rows(output, start, end, filters or {})
    return islice((row for index, row in enumerate(rows) if index >= offset), limit)


def compact_output(path: Path, max_bytes: int, keep_bytes: int) -> None:
    """Keep only the trailing window of ``path`` when it exceeds ``max_bytes``."""
    if not path.exists():
        return
    size = path.stat().st_size
    if size <= max_bytes:
        return
    keep = min(keep_bytes, size)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with path.open("rb") as source, tmp.open("wb") as target:
        if size > keep:
            source.seek(size - keep - 1)
            source.readline()
        shutil.copyfileobj(source, target, length=64 * 1024)
    tmp.replace(path)


def validate(trace):
    """Return the trace as a log record, or None when a field is malformed."""
    if not isinstance(trace, dict) or not all(
        isinstance(trace.get(field), str) and len(trace[field]) <= limit
        for field, limit in (
            ("flow_id", 16),
            ("packet_id", 5),
            ("src", 15),
            ("dst", 15),
        )
    ):
        return None
    if not all(
        type(trace.get(field)) is int and 0 <= trace[field] <= maximum
        for field, maximum in (
            ("protocol", 255),
            ("src_port", 65535),
            ("dst_port", 65535),
            ("ecn", 3),
            ("m", 1),
            ("e", 1),
            ("packet_timestamp", 2**63 - 1),
        )
    ):
        return None
    hops = trace.get("hop_sequence")
    if not isinstance(hops, list) or len(hops) > MAX_HOPS:
        return None
    for hop in hops:
        if (
            not isinstance(hop, dict)
            or not isinstance(hop.get("switch"), str)
            or len(hop["switch"]) > 32
            or type(hop.get("sink")) is not bool
            or not all(
                type(hop.get(field)) is int and 0 <= hop[field] <= maximum
                for field, maximum in (
                    ("switch_id", 2**32 - 1),
                    ("ingress_port", 511),
                    ("egress_port", 511),
                    ("hop_latency", 2**32 - 1),
                    ("queue_occupancy", 64),
                )
            )
        ):
            return None
    fields = ("flow_id", "packet_id", "packet_timestamp", "src", "dst", "protocol")
    record = {field: trace[field] for field in fields}
    record.update(
        src_port=trace["src_port"],
        dst_port=trace["dst_port"],
        ecn=trace["ecn"],
        m=trace["m"],
        e=trace["e"],
        hop_sequence=[
            {
                field: hop[field]
                for field in (
                    "switch_id",
                    "switch",
                    "ingress_port",
                    "egress_port",
                    "hop_latency",
                    "queue_occupancy",
                    "sink",
                )
            }
            for hop in hops
        ],
        trace_complete=not (trace["m"] or trace["e"]),
    )
    return record


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--listen", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=32766)
    parser.add_argument("--output", required=True)
    parser.add_argument(
        "--page",
        nargs=4,
        type=int,
        metavar=("START_NS", "END_NS", "LIMIT", "OFFSET"),
    )
    parser.add_argument("--summary", action="store_true")
    parser.add_argument("--path-switch-id", type=int)
    parser.add_argument("--path-switch")
    parser.add_argument("--filters", type=json.loads)
    parser.add_argument("--metrics", help="Prometheus textfile to keep up to date")
    args = parser.parse_args()
    output = Path(args.output)
    if args.page:
        for row in query_page(
            output,
            *args.page,
            summary=args.summary,
            filters=args.filters,
            path_switch=(
                args.path_switch if args.path_switch_id is None else args.path_switch_id
            ),
        ):
            print(json.dumps(row))
        return
    history = History(output.parent)
    output.parent.mkdir(parents=True, exist_ok=True)
    metrics = None
    if args.metrics:
        metrics = Metrics(Path(args.metrics))
        metrics.path.parent.mkdir(parents=True, exist_ok=True)
        metrics.write()
    last_metrics = int(time.time())
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((args.listen, args.port))
    sock.settimeout(1.0)
    while True:
        try:
            raw, _peer = sock.recvfrom(MAX_DATAGRAM + 1)
        except TimeoutError:
            history.advance(int(time.time()))
            history.flush()
            if metrics:
                metrics.write()
            continue
        if len(raw) > MAX_DATAGRAM:
            continue
        try:
            trace = json.loads(raw)
            record = validate(trace)
        except (ValueError, TypeError, RecursionError):
            continue
        if record is None:
            continue
        # The sink names itself even when it set E and added no hop.
        sink = trace.get("sink_switch")
        if not isinstance(sink, str) or len(sink) > 32:
            sink = ""
        now = int(time.time())
        history.observe(record, now)
        if metrics:
            metrics.observe(record, sink)
            if now != last_metrics:
                metrics.write()
                last_metrics = now
        with output.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        compact_output(output, MAX_OUTPUT_BYTES, KEEP_OUTPUT_BYTES)


if __name__ == "__main__":
    main()
