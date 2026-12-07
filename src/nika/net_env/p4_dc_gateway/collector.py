#!/usr/bin/env python3
"""Collect JSON INT-MX hop reports over UDP and preserve observed traces."""

from __future__ import annotations

import argparse
import json
import mmap
import shutil
import socket
import time
from collections import OrderedDict
from itertools import islice
from pathlib import Path

# Bound in-flight state and the on-disk window so flood-rate INT cannot OOM the
# 256 MiB collector cgroup (JSONL page cache counts toward the limit).
MAX_TRACES = 4096
MAX_HOPS = 32
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
KEEP_OUTPUT_BYTES = 16 * 1024 * 1024
# Hop reports travel as separate datagrams and can arrive after the sink's
# report, so a trace keeps accepting hops for this long after it completes.
LATE_HOP_SECONDS = 10.0

TraceKey = tuple[str, str]


# Each file holds one ten-second interval. The largest gateway topology has
# fewer than 512 directed switch ports. One extra slot covers bucket alignment.
BUCKET_SECONDS = 10
HISTORY_SLOTS = 91
MAX_PORTS = 512


class PortStats:
    def __init__(self):
        self.count = self.ce = self.marked = self.latency_sum = self.depth_sum = 0
        self.depth_min = self.latency_min = None
        self.depth_max = self.latency_max = 0
        self.histogram = [0] * 49  # BMv2 latency in microseconds (bit<48>)

    def observe(self, latency, depth, ce, marked):
        self.count += 1
        self.ce += ce
        self.marked += marked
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
        for index, count in enumerate(self.histogram):
            cumulative += count
            if cumulative * 100 >= self.count * 95:
                break
        return dict(
            report_count=self.count,
            ce_reports=self.ce,
            ecn_marks=self.marked,
            hop_latency_min=self.latency_min,
            hop_latency_avg=self.latency_sum / self.count,
            hop_latency_max=self.latency_max,
            hop_latency_p95_upper=min(self.latency_max, (1 << index) * 1000 - 1),
            queue_occupancy_min=self.depth_min,
            queue_occupancy_avg=self.depth_sum / self.count,
            queue_occupancy_max=self.depth_max,
        )


class History:
    def __init__(self, directory):
        self.directory = directory
        self.bucket = None
        self.ports = {}
        self.paths = {}
        self.last_write = None
        self.dirty = False

    def advance(self, second):
        bucket = second // BUCKET_SECONDS
        if bucket != self.bucket:
            self.flush()
            self.ports.clear()
            self.paths.clear()
            self.bucket = bucket

    def record_path(self, sequence):
        delivered = any(hop["sink"] for hop in sequence)
        hops = sequence if delivered else sequence[-1:]
        for key in {
            (hop["switch_id"], hop["switch"], hop["egress_port"], hop["dst"])
            for hop in hops
        }:
            if key not in self.paths:
                # Cover 16 service destinations per port on the largest topology.
                if len(self.paths) >= MAX_PORTS * 16:
                    continue
                self.paths[key] = [0, 0]
            self.paths[key][0 if delivered else 1] += 1
            self.dirty = True

    def observe(self, hop, second):
        self.advance(second)
        key = hop["switch_id"], hop["switch"], hop["egress_port"]
        if key not in self.ports:
            if len(self.ports) >= MAX_PORTS:
                return
            self.ports[key] = PortStats()
        self.ports[key].observe(
            hop["hop_latency"],
            hop["queue_occupancy"],
            hop["ecn"] == 3,
            hop.get("ecn_marked", False),
        )
        self.dirty = True
        if second != self.last_write:
            self.flush()
            self.last_write = second

    def flush(self):
        if not self.dirty:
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
        path_slot = slot.with_suffix(".paths")
        with tmp.open("w") as handle:
            json.dump(
                [start, [[*key, *counts] for key, counts in self.paths.items()]],
                handle,
                separators=(",", ":"),
            )
        tmp.replace(path_slot)
        self.dirty = False


def retained_buckets(start, end):
    current = int(time.time()) // BUCKET_SECONDS
    newest = min(current, end // (BUCKET_SECONDS * 10**9))
    oldest = max(current - HISTORY_SLOTS + 1, start // (BUCKET_SECONDS * 10**9))
    return range(newest, oldest - 1, -1)


def path_rows(directory, start, end, switch):
    """Count finalized paths on a switch given by P4Runtime ID (int) or name (str)."""
    # Each path belongs to the bucket in which the collector finalized its trace.
    field = 0 if isinstance(switch, int) else 1
    ports = {}
    for bucket in retained_buckets(start, end):
        path = directory / f"int-history-{bucket % HISTORY_SLOTS}.paths"
        try:
            with path.open() as handle:
                timestamp, rows = json.load(handle)
        except FileNotFoundError:
            continue
        if timestamp != bucket * BUCKET_SECONDS * 10**9:
            continue
        for row in rows:
            if row[field] != switch:
                continue
            sid, name, port, dst, with_sink, ended_here = row
            if port not in ports:
                ports[port] = [sid, name, 0, 0, set()]
            counts = ports[port]
            counts[2] += with_sink
            counts[3] += ended_here
            if ended_here:
                counts[4].add(dst)
    for port, (sid, name, with_sink, ended_here, destinations) in sorted(ports.items()):
        yield dict(
            switch_id=sid,
            switch=name,
            egress_port=port,
            with_sink=with_sink,
            ended_here=ended_here,
            ended_here_destinations=len(destinations),
        )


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
    """Scan newest updates first. Atomic compaction keeps the opened inode stable."""
    if not output.exists():
        return
    now = time.time_ns()
    newer_snapshot = set()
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
                key = row["flow_id"], row["packet_id"]
                # A one-hop snapshot starts a trace. Older rows with this
                # key belong to a previous use of the same IPv4 packet ID.
                superseded = key in newer_snapshot
                if len(row["hop_sequence"]) == 1:
                    newer_snapshot.discard(key)
                else:
                    newer_snapshot.add(key)
                if superseded:
                    continue
                ts = row["packet_timestamp"]
                if not start <= ts <= end:
                    continue
                if not row["trace_complete"] and now - ts < 2_000_000_000:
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


def _record(key: TraceKey, sequence: list[dict]) -> dict:
    latest = sequence[-1]
    sink_seen = any(bool(item.get("sink")) for item in sequence)
    return {
        "flow_id": key[0],
        "packet_id": key[1],
        "packet_timestamp": latest.get("packet_timestamp"),
        "src": latest.get("src"),
        "dst": latest.get("dst"),
        "protocol": latest.get("protocol"),
        "src_port": latest.get("src_port"),
        "dst_port": latest.get("dst_port"),
        "hop_sequence": list(sequence),
        "sink_seen": sink_seen,
        "trace_complete": sink_seen,
    }


class TraceBuffer:
    """Merge late reports and count a path once when its trace leaves the buffer."""

    def __init__(
        self,
        on_finalized,
        max_traces=MAX_TRACES,
        max_hops=MAX_HOPS,
        max_buffered_hops=3 * MAX_TRACES,
    ):
        self.traces: OrderedDict[TraceKey, list[dict]] = OrderedDict()
        self.deadlines: OrderedDict[TraceKey, float] = OrderedDict()
        self.buffered_hops = 0
        self.on_finalized = on_finalized
        self.max_traces = max_traces
        self.max_hops = max_hops
        self.max_buffered_hops = max_buffered_hops

    def finalize(self, key):
        sequence = self.traces.pop(key)
        self.deadlines.pop(key)
        self.buffered_hops -= len(sequence)
        self.on_finalized(sequence)

    def expire(self, now):
        while self.deadlines:
            key, deadline = next(iter(self.deadlines.items()))
            if now <= deadline:
                break
            self.finalize(key)

    def append(self, hop, now):
        self.expire(now)
        key = hop["flow_id"], hop["packet_id"]
        if key not in self.traces:
            self.traces[key] = []
            self.deadlines[key] = now + LATE_HOP_SECONDS
        self.traces.move_to_end(key)
        sequence = self.traces[key]
        if hop["sink"] and not any(item["sink"] for item in sequence):
            self.deadlines[key] = now + LATE_HOP_SECONDS
            self.deadlines.move_to_end(key)
        sequence.append(hop)
        self.buffered_hops += 1
        sequence.sort(key=lambda item: item["packet_timestamp"])
        record = _record(key, sequence)
        if len(sequence) >= self.max_hops:
            self.finalize(key)
        while (
            len(self.traces) > self.max_traces
            or self.buffered_hops > self.max_buffered_hops
        ):
            self.finalize(next(iter(self.traces)))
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
    traces = TraceBuffer(history.record_path)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((args.listen, args.port))
    sock.settimeout(1.0)
    while True:
        try:
            raw, _peer = sock.recvfrom(1025)
        except socket.timeout:
            history.advance(int(time.time()))
            traces.expire(time.monotonic())
            history.flush()
            continue
        if len(raw) > 1024:
            continue
        try:
            hop = json.loads(raw)
            if not isinstance(hop, dict) or not all(
                isinstance(hop.get(field), str) for field in ("flow_id", "packet_id")
            ):
                continue
            if (
                not isinstance(hop.get("dst"), str)
                or len(hop["dst"]) > 15
                or not isinstance(hop.get("switch"), str)
                or len(hop["switch"]) > 32
                or type(hop.get("ecn_marked", False)) is not bool
                or type(hop.get("sink")) is not bool
            ):
                continue
            if not all(
                type(hop.get(field)) is int and 0 <= hop[field] <= maximum
                for field, maximum in (
                    ("hop_latency", ((1 << 48) - 1) * 1000),
                    ("queue_occupancy", 64),
                    ("switch_id", 65535),
                    ("egress_port", 511),
                    ("ecn", 3),
                    ("packet_timestamp", 2**63 - 1),
                )
            ):
                continue
        except (ValueError, TypeError, RecursionError):
            continue
        history.observe(hop, int(time.time()))
        record = traces.append(hop, time.monotonic())
        with output.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        compact_output(output, MAX_OUTPUT_BYTES, KEEP_OUTPUT_BYTES)


if __name__ == "__main__":
    main()
