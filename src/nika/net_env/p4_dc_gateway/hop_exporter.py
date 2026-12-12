#!/usr/bin/env python3
"""Export the INT-MD stack of each sink report as one JSON packet trace."""

from __future__ import annotations

import argparse
import hashlib
import json
import socket
import struct
import time

REPORT_ETHERTYPE = 0x88B5
PROTO_INT = 253
INT_TYPE_MD = 1
# Words per instruction bit, bit 0 (most significant) first. Bits 9-15 add
# nothing in this pipeline.
INSTRUCTION_WORDS = (1, 1, 1, 1, 2, 2, 2, 1, 1)


def _hop(words: bytes, instructions: int) -> dict:
    """Decode one hop's metadata in bitmap order."""
    hop: dict = {}
    offset = 0
    for bit, size in enumerate(INSTRUCTION_WORDS):
        if not instructions & (0x8000 >> bit):
            continue
        field = words[offset : offset + size * 4]
        offset += size * 4
        if bit == 0:
            hop["switch_id"] = struct.unpack("!I", field)[0]
        elif bit == 1:
            hop["ingress_port"], hop["egress_port"] = struct.unpack("!HH", field)
        elif bit == 2:
            hop["hop_latency"] = struct.unpack("!I", field)[0]
        elif bit == 3:
            hop["queue_occupancy"] = int.from_bytes(field[1:], "big")
    return hop


def parse_report(frame: bytes) -> dict | None:
    """Parse a sink report: Ethernet, IPv4, INT shim, INT-MD header, stack, L4."""
    if len(frame) < 34 or frame[12:14] != b"\x88\xb5":
        return None
    ip = 14
    ihl = (frame[ip] & 0x0F) * 4
    if frame[ip] >> 4 != 4 or ihl < 20 or frame[ip + 9] != PROTO_INT:
        return None
    shim = ip + ihl
    if len(frame) < shim + 16 or frame[shim] >> 4 != INT_TYPE_MD:
        return None
    length, protocol = frame[shim + 1], frame[shim + 3]
    md = shim + 4
    flags = frame[md]
    hop_ml = struct.unpack("!H", frame[md + 2 : md + 4])[0] >> 8 & 0x1F
    instructions = struct.unpack("!H", frame[md + 4 : md + 6])[0]
    stack = frame[md + 12 : shim + 4 + length * 4]
    l4 = shim + 4 + length * 4
    if length < 3 or not hop_ml or len(stack) != (length - 3) * 4:
        return None
    stride = hop_ml * 4
    # Each hop prepends its metadata, so the stack lists the newest hop first.
    hops = [
        _hop(stack[start : start + stride], instructions)
        for start in range(0, len(stack) - stride + 1, stride)
    ][::-1]
    src_port = dst_port = 0
    if protocol in (6, 17) and len(frame) >= l4 + 4:
        src_port, dst_port = struct.unpack("!HH", frame[l4 : l4 + 4])
    src = socket.inet_ntoa(frame[ip + 12 : ip + 16])
    dst = socket.inet_ntoa(frame[ip + 16 : ip + 20])
    identity = f"{src}|{dst}|{protocol}|{src_port}|{dst_port}".encode()
    return {
        "flow_id": hashlib.blake2b(identity, digest_size=8).hexdigest(),
        "packet_id": str(struct.unpack("!H", frame[ip + 4 : ip + 6])[0]),
        "src": src,
        "dst": dst,
        "protocol": protocol,
        "src_port": src_port,
        "dst_port": dst_port,
        "ecn": frame[ip + 1] & 0x03,
        "m": flags >> 1 & 1,
        "e": flags >> 2 & 1,
        "hop_sequence": hops,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--switch-id", type=int, required=True)
    parser.add_argument("--switch-names", type=json.loads, required=True)
    parser.add_argument("--collector", required=True)
    args = parser.parse_args()
    names = {int(key): value for key, value in args.switch_names.items()}
    capture = socket.socket(
        socket.AF_PACKET, socket.SOCK_RAW, socket.htons(REPORT_ETHERTYPE)
    )
    capture.bind(("int-reports", REPORT_ETHERTYPE))
    export = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    while True:
        trace = parse_report(capture.recv(65535))
        if trace is None:
            continue
        for hop in trace["hop_sequence"]:
            hop["switch"] = names.get(hop.get("switch_id"), "")
            hop["sink"] = hop.get("switch_id") == args.switch_id
        trace["sink_switch"] = names.get(args.switch_id, "")
        trace["packet_timestamp"] = time.time_ns()
        export.sendto(
            json.dumps(trace, separators=(",", ":")).encode(), (args.collector, 32766)
        )


if __name__ == "__main__":
    main()
