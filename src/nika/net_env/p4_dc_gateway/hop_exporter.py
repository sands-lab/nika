#!/usr/bin/env python3
"""Export observed per-hop metadata from BMv2 dataplane interfaces."""

from __future__ import annotations

import argparse
import hashlib
import json
import socket
import struct
import time

REPORT_ETHERTYPE = 0x88B5
PROTO_INT_MX = 253


def parse_packet(frame: bytes) -> dict | None:
    if len(frame) < 46 or frame[12:14] != b"\x88\xb5":
        return None
    ingress, egress, flags, depth = struct.unpack_from("!HHBB", frame, 14)
    latency_ns = int.from_bytes(frame[20:26], "big") * 1000
    ip = 26
    ihl = (frame[ip] & 0x0F) * 4
    if frame[ip] >> 4 != 4 or ihl < 20 or len(frame) < ip + ihl:
        return None
    protocol = frame[ip + 9]
    packet_id = struct.unpack("!H", frame[ip + 4 : ip + 6])[0]
    src = socket.inet_ntoa(frame[ip + 12 : ip + 16])
    dst = socket.inet_ntoa(frame[ip + 16 : ip + 20])
    offset = ip + ihl
    if protocol == PROTO_INT_MX:
        if len(frame) < offset + 7:
            return None
        protocol = frame[offset + 2]
        offset += 7
    src_port = dst_port = 0
    if protocol in (6, 17) and len(frame) >= offset + 4:
        src_port, dst_port = struct.unpack("!HH", frame[offset : offset + 4])
    identity = f"{src}|{dst}|{protocol}|{src_port}|{dst_port}".encode()
    return {
        "flow_id": hashlib.blake2b(identity, digest_size=8).hexdigest(),
        "packet_id": str(packet_id),
        "src": src,
        "dst": dst,
        "protocol": protocol,
        "src_port": src_port,
        "dst_port": dst_port,
        "ecn": frame[ip + 1] & 0x03,
        "ecn_marked": bool(flags & 1),
        "m": (flags >> 7) & 1,
        "e": (flags >> 6) & 1,
        "ingress_port": ingress,
        "egress_port": egress,
        "queue_occupancy": depth,
        "hop_latency": latency_ns,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--switch-id", type=int, required=True)
    parser.add_argument("--switch-name", required=True)
    parser.add_argument("--role", required=True)
    parser.add_argument("--collector", required=True)
    args = parser.parse_args()
    capture = socket.socket(
        socket.AF_PACKET, socket.SOCK_RAW, socket.htons(REPORT_ETHERTYPE)
    )
    capture.bind(("int-reports", REPORT_ETHERTYPE))
    export = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    while True:
        report = parse_packet(capture.recv(65535))
        if report is None:
            continue
        now = time.time_ns()
        report.update(
            packet_timestamp=now,
            switch_id=args.switch_id,
            switch=args.switch_name,
            ingress_timestamp=now - report["hop_latency"],
            egress_timestamp=now,
            sink=args.role == "leaf",
        )
        export.sendto(
            json.dumps(report, separators=(",", ":")).encode(), (args.collector, 32766)
        )


if __name__ == "__main__":
    main()
