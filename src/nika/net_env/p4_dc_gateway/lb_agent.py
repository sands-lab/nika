#!/usr/bin/env python3
"""Gateway-local L4 load-balancer agent: connection learning and pool updates.

``serve`` is the switch-CPU learner of a SilkRoad-style stateful load
balancer.  It watches the BMv2 dataplane interfaces: a client SYN to the VIP
opens a *pending* connection, and the translated SYN the pipeline emits tells
which DIP the current pool version chose.  ``learning_delay_ms`` after the SYN
the learner pins that 5-tuple to that DIP in the size-limited
``lb_conn_table``; RST, FIN (after a short grace) and idleness remove it.
Until a connection is learned, its packets are mapped by the pool hash alone.
The learner pins at most ``max_connections`` connections; when the table is
full, a new connection stays unpinned and that is logged.  The delay and the
limit are read from ``--config``; the live state is written to ``--status``.

A routine pool update flips the VIP to the other pool version, whose buckets
map to a rotated DIP list, as operators do during deploys and scaling.
``serve`` performs one every ``--update-interval`` seconds (random within the
range); ``update`` performs one on demand.  Learned connections keep their DIP;
pending ones follow the new pool.  Before flipping, the agent waits up to
``DRAIN_WAIT_SEC`` for pending connections to be learned, then flips anyway.
Updates and resets of unlearned connections are logged.

The learner holds P4Runtime election id 0, below the fabric manager's, so a
manager connection preempts it and it resumes as primary afterwards; writes
refused while it is a backup are retried.
"""

from __future__ import annotations

import argparse
import ctypes
import heapq
import json
import os
import queue
import random
import socket
import struct
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import p4.v1.p4runtime_pb2 as p4runtime_pb2
    from p4.v1.p4runtime_pb2 import Update

ETH_P_ALL = 3
SO_ATTACH_FILTER = 26
PACKET_OUTGOING = 4
TCP_FIN, TCP_SYN, TCP_RST, TCP_ACK = 0x01, 0x02, 0x04, 0x10
FIN_GRACE_SEC = 2.0
FULL_LOG_SEC = 10.0
PENDING_TIMEOUT_SEC = 10.0
IDLE_TIMEOUT_SEC = 300.0
DRAIN_WAIT_SEC = 0.1
RETRY_SEC = 0.05
RECONNECT_SEC = 1.0
LEARNER_ELECTION_ID = 0
OPERATOR_ELECTION_ID = 1


def log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    print(f"{stamp} lb-agent: {message}", flush=True)


def _value(raw: bytes) -> bytes:
    return raw.lstrip(b"\0") or b"\0"


class Switch:
    """One P4Runtime stream to the local BMv2 at a fixed election id."""

    def __init__(self, device_id: int, election_id: int):
        import grpc
        import p4.v1.p4runtime_pb2 as p4runtime_pb2
        from p4.v1 import p4runtime_pb2_grpc

        self.device_id = device_id
        self.election_id = election_id
        self.channel = grpc.insecure_channel("127.0.0.1:9559")
        self.stub = p4runtime_pb2_grpc.P4RuntimeStub(self.channel)
        self.requests: queue.Queue = queue.Queue()
        self.alive = True
        self.arbitrated = threading.Event()
        arbitration = p4runtime_pb2.StreamMessageRequest()
        arbitration.arbitration.device_id = device_id
        arbitration.arbitration.election_id.low = election_id
        self.requests.put(arbitration)
        self.stream = self.stub.StreamChannel(iter(self.requests.get, None))
        try:
            self._handshake()
        except BaseException:
            self.close()
            raise

    def _handshake(self) -> None:
        import p4.v1.p4runtime_pb2 as p4runtime_pb2

        threading.Thread(target=self._listen, daemon=True).start()
        if not self.arbitrated.wait(10):
            raise TimeoutError("P4Runtime arbitration timeout")
        request = p4runtime_pb2.GetForwardingPipelineConfigRequest(
            device_id=self.device_id,
            response_type=p4runtime_pb2.GetForwardingPipelineConfigRequest.P4INFO_AND_COOKIE,
        )
        p4info = self.stub.GetForwardingPipelineConfig(
            request, timeout=10
        ).config.p4info
        self.tables = {
            t.preamble.name.rsplit(".", 1)[-1]: (
                t.preamble.id,
                [f.id for f in sorted(t.match_fields, key=lambda f: f.id)],
            )
            for t in p4info.tables
        }
        self.actions = {
            a.preamble.name.rsplit(".", 1)[-1]: a.preamble.id for a in p4info.actions
        }

    def _listen(self) -> None:
        import grpc

        try:
            for message in self.stream:
                if message.HasField("arbitration"):
                    self.arbitrated.set()
        except grpc.RpcError:
            # Closing the channel cancels this stream. On an unexpected
            # disconnect, marking it dead makes the next write reconnect.
            pass
        self.alive = False
        self.arbitrated.set()

    def entry(
        self, table: str, key: list[bytes], action: str | None = None, arg: bytes = b""
    ) -> p4runtime_pb2.TableEntry:
        import p4.v1.p4runtime_pb2 as p4runtime_pb2

        table_id, field_ids = self.tables[table]
        entry = p4runtime_pb2.TableEntry(table_id=table_id)
        for field_id, raw in zip(field_ids, key, strict=True):
            match = entry.match.add()
            match.field_id = field_id
            match.exact.value = _value(raw)
        if action is not None:
            entry.action.action.action_id = self.actions[action]
            param = entry.action.action.params.add()
            param.param_id = 1
            param.value = _value(arg)
        return entry

    def write(self, kind: Update.Type, entries: list[p4runtime_pb2.TableEntry]) -> None:
        import p4.v1.p4runtime_pb2 as p4runtime_pb2

        request = p4runtime_pb2.WriteRequest(device_id=self.device_id)
        request.election_id.low = self.election_id
        for entry in entries:
            update = request.updates.add()
            update.type = kind
            update.entity.table_entry.CopyFrom(entry)
        self.stub.Write(request, timeout=10)

    def read(self, table: str) -> list[p4runtime_pb2.TableEntry]:
        import p4.v1.p4runtime_pb2 as p4runtime_pb2

        request = p4runtime_pb2.ReadRequest(device_id=self.device_id)
        request.entities.add().table_entry.table_id = self.tables[table][0]
        return [
            entity.table_entry
            for response in self.stub.Read(request, timeout=10)
            for entity in response.entities
        ]

    def close(self) -> None:
        self.requests.put(None)
        self.channel.close()


def attach_port_filter(capture: socket.socket, port: int) -> None:
    """Keep only IPv4 TCP frames to or from ``port`` (``tcpdump -dd``)."""
    program = [
        (0x28, 0, 0, 0x0000000C),
        (0x15, 0, 10, 0x00000800),
        (0x30, 0, 0, 0x00000017),
        (0x15, 0, 8, 0x00000006),
        (0x28, 0, 0, 0x00000014),
        (0x45, 6, 0, 0x00001FFF),
        (0xB1, 0, 0, 0x0000000E),
        (0x48, 0, 0, 0x0000000E),
        (0x15, 2, 0, port),
        (0x48, 0, 0, 0x00000010),
        (0x15, 0, 1, port),
        (0x6, 0, 0, 0x00040000),
        (0x6, 0, 0, 0x00000000),
    ]
    code = ctypes.create_string_buffer(
        b"".join(struct.pack("HBBI", *insn) for insn in program)
    )
    fprog = struct.pack("HL", len(program), ctypes.addressof(code))
    capture.setsockopt(socket.SOL_SOCKET, SO_ATTACH_FILTER, fprog)


def parse_tcp(frame: bytes) -> tuple[str, str, int, int, int] | None:
    if len(frame) < 34 or frame[12:14] != b"\x08\x00" or frame[23] != 6:
        return None
    off = 14 + (frame[14] & 0x0F) * 4
    if len(frame) < off + 14:
        return None
    sport, dport = struct.unpack("!HH", frame[off : off + 4])
    return (
        socket.inet_ntoa(frame[26:30]),
        socket.inet_ntoa(frame[30:34]),
        sport,
        dport,
        frame[off + 13],
    )


def read_config(path: str, current: dict[str, int]) -> dict[str, int]:
    """Agent settings from ``path``; a missing or bad value keeps ``current``."""
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return dict(current)
    config = dict(current)
    for key in current:
        try:
            config[key] = int(raw[key])
        except (KeyError, TypeError, ValueError):
            # A partial live edit keeps this field's last valid value.
            pass
    return config


def flip_pool(switch: Switch, vip: str, vip_port: int) -> tuple[int, int]:
    """Point the VIP at the other pool version, creating it on first use."""
    from p4.v1.p4runtime_pb2 import Update

    vip_key = [socket.inet_aton(vip), struct.pack("!H", vip_port), bytes([6])]
    current = switch.read("lb_vip")[0].action.action.params[0].value[-1]
    target = 2 if current == 1 else 1
    pools: dict[int, dict[int, bytes]] = {}
    for entry in switch.read("lb_pool"):
        version = entry.match[0].exact.value[-1]
        bucket = entry.match[1].exact.value[-1]
        dip = entry.action.action.params[0].value.rjust(4, b"\0")
        pools.setdefault(version, {})[bucket] = dip
    if target not in pools:
        layout = pools[current]
        dips = sorted(set(layout.values()))
        switch.write(
            Update.INSERT,
            [
                switch.entry(
                    "lb_pool",
                    [bytes([target]), bytes([bucket])],
                    "set_pool_dip",
                    dips[(dips.index(dip) + 1) % len(dips)],
                )
                for bucket, dip in sorted(layout.items())
            ],
        )
    switch.write(
        Update.MODIFY,
        [switch.entry("lb_vip", vip_key, "set_lb_vip", bytes([target]))],
    )
    return current, target


class _Learner:
    """Records one gateway's pending and installed connection mappings."""

    def __init__(self, args: argparse.Namespace, config: dict[str, int]):
        self.args = args
        self.config = config
        self.vip = socket.inet_aton(self.args.vip)
        self.switch: Switch | None = None
        self.pending: dict[tuple[str, int], tuple[float, str | None]] = {}
        self.learned: dict[tuple[str, int], str] = {}  # key -> dip
        self.last_seen: dict[tuple[str, int], float] = {}
        # (when, action, key, syn_time): a learn only applies to the SYN that scheduled it.
        self.due: list[tuple[float, str, tuple[str, int], float]] = []
        self.installs = self.insert_failures = self.deletes = 0
        self.last_learn_ms: int | None = None
        # Table-full reports, at most one log line per FULL_LOG_SEC.
        self.full_log_at = 0.0
        self.suppressed = 0
        self.reconnect_at = 0.0
        low, _, high = self.args.update_interval.partition("-")
        self.rng = random.Random(self.args.device_id)
        self.interval = (float(low), float(high or low))
        self.next_update = (
            time.time() + self.rng.uniform(*self.interval)
            if self.interval[1] > 0
            else float("inf")
        )
        self.drain_until: float | None = None
        self.last_update = 0.0

    def disconnect(self) -> None:
        if self.switch is not None:
            self.switch.close()
            self.switch = None

    def connect(self) -> Switch | None:
        if self.switch is None or not self.switch.alive:
            self.disconnect()
            if time.time() < self.reconnect_at:
                return None
            self.reconnect_at = time.time() + RECONNECT_SEC
            self.switch = Switch(self.args.device_id, LEARNER_ELECTION_ID)
        return self.switch

    def conn_key(self, key: tuple[str, int]) -> list[bytes]:
        return [
            socket.inet_aton(key[0]),
            self.vip,
            bytes([6]),
            struct.pack("!H", key[1]),
            struct.pack("!H", self.args.vip_port),
        ]

    def write(
        self, kind: Update.Type, key: tuple[str, int], dip: str | None = None
    ) -> bool | None:
        """True on success, None to retry later, False to give up."""
        import grpc
        from p4.v1.p4runtime_pb2 import Update

        retryable = (
            grpc.StatusCode.PERMISSION_DENIED,  # preempted by a manager
            grpc.StatusCode.UNAVAILABLE,
            grpc.StatusCode.DEADLINE_EXCEEDED,
        )
        try:
            active = self.connect()
            if active is None:
                return None
            action = "set_lb_dip" if dip else None
            arg = socket.inet_aton(dip) if dip else b""
            entry = active.entry("lb_conn_table", self.conn_key(key), action, arg)
            try:
                active.write(kind, [entry])
            except grpc.RpcError as exc:
                if kind != Update.INSERT or exc.code() in retryable:
                    raise
                # BMv2 reports ALREADY_EXISTS as UNKNOWN with per-update
                # details, so take over a leftover entry; a full table makes
                # the MODIFY fail too.
                active.write(Update.MODIFY, [entry])
            return True
        except grpc.RpcError as exc:
            if exc.code() in retryable:
                if exc.code() != grpc.StatusCode.PERMISSION_DENIED and self.switch:
                    self.disconnect()
                return None
            return False  # table full, entry gone after a pipeline reload
        except Exception:  # noqa: BLE001 - reload P4Info after unexpected pipeline or write error
            # A manager may replace the pipeline between arbitration and a
            # write, invalidating table IDs.
            self.disconnect()
            return None

    def observe(
        self, packet: tuple[str, str, int, int, int], outgoing: bool, now: float
    ) -> None:
        src, dst, sport, dport, flags = packet
        key = (src, sport)
        if not outgoing and dst == self.args.vip and dport == self.args.vip_port:
            if flags & (TCP_RST | TCP_FIN):
                grace = 0.0 if flags & TCP_RST else FIN_GRACE_SEC
                heapq.heappush(self.due, (now + grace, "forget", key, 0.0))
            elif flags & TCP_SYN and not flags & TCP_ACK:
                if key not in self.learned and key not in self.pending:
                    self.pending[key] = (now, None)
            if key in self.pending or key in self.learned:
                self.last_seen[key] = now
        elif (
            outgoing
            and src == self.args.vip
            and sport == self.args.vip_port
            and flags & TCP_RST
        ):
            # A backend reset the connection.
            if (dst, dport) not in self.learned:
                log(
                    f"backend reset connection from {dst}:{dport} "
                    f"(not in lb_conn_table; "
                    f"{'pending' if (dst, dport) in self.pending else 'unknown'}; "
                    f"last pool update {now - self.last_update:.0f}s ago)"
                    if self.last_update
                    else f"backend reset connection from {dst}:{dport}"
                )
            heapq.heappush(self.due, (now, "forget", (dst, dport), 0.0))
        elif (
            outgoing
            and flags & TCP_SYN
            and not flags & TCP_ACK
            and dport == self.args.vip_port
            and dst != self.args.vip
            and key in self.pending
            and self.pending[key][1] is None
        ):
            # The pipeline's own translation decision for this SYN.
            started = self.pending[key][0]
            self.pending[key] = (started, dst)
            heapq.heappush(
                self.due,
                (
                    started + self.config["learning_delay_ms"] / 1000.0,
                    "learn",
                    key,
                    started,
                ),
            )

    def apply_due(self, now: float) -> None:
        from p4.v1.p4runtime_pb2 import Update

        while self.due and self.due[0][0] <= now:
            _, action, key, stamp = heapq.heappop(self.due)
            if action == "learn":
                if key not in self.pending:
                    continue
                started, dip = self.pending[key]
                if started != stamp or dip is None:
                    continue
                if len(self.learned) >= self.config["max_connections"]:
                    result = False
                else:
                    result = self.write(Update.INSERT, key, dip)
                if result is None:
                    heapq.heappush(self.due, (now + RETRY_SEC, action, key, stamp))
                    break
                del self.pending[key]
                if result:
                    self.learned[key] = dip
                    self.installs += 1
                    self.last_learn_ms = round((time.time() - started) * 1000)
                else:
                    self.insert_failures += 1
                    self.last_seen.pop(key, None)
                    if now - self.full_log_at >= FULL_LOG_SEC:
                        more = self.suppressed
                        log(
                            f"lb_conn_table full: connection from {key[0]}:{key[1]} "
                            f"not learned"
                            + (f" ({more} more since last report)" if more else "")
                        )
                        self.full_log_at = now
                        self.suppressed = 0
                    else:
                        self.suppressed += 1
            elif action == "forget":
                self.pending.pop(key, None)
                if key in self.learned:
                    result = self.write(Update.DELETE, key)
                    if result is None:
                        heapq.heappush(self.due, (now + RETRY_SEC, action, key, stamp))
                        break
                    del self.learned[key]
                    self.deletes += int(result)
                self.last_seen.pop(key, None)

    def rotate_pool(self, now: float) -> None:
        import grpc

        if self.pending and self.drain_until is None:
            self.drain_until = now + DRAIN_WAIT_SEC
        if self.pending and now < (self.drain_until or now):
            return
        unlearned = len(self.pending)
        try:
            active = self.connect()
            if active is None:
                raise ConnectionError("P4Runtime unavailable")
            current, target = flip_pool(active, self.args.vip, self.args.vip_port)
        except (grpc.RpcError, ConnectionError, KeyError, IndexError) as exc:
            log(f"pool update failed, retrying: {exc!r}"[:200])
            if isinstance(exc, KeyError):
                self.disconnect()
            self.next_update = now + RECONNECT_SEC
        else:
            self.last_update = time.time()
            log(
                f"pool update: {self.args.vip}:{self.args.vip_port} "
                f"version {current} -> {target}; "
                f"{len(self.learned)} connections keep their backend"
            )
            if unlearned:
                log(
                    f"WARNING pool update with {unlearned} connection(s) "
                    f"not yet in lb_conn_table; "
                    f"they follow pool version {target}"
                )
            self.next_update = now + self.rng.uniform(*self.interval)
        self.drain_until = None

    def refresh(self, now: float) -> None:
        """Reload limits, expire idle flows and publish the learner status."""
        self.config = read_config(self.args.config, self.config)
        delay_ms = self.config["learning_delay_ms"]
        for key, (started, _dip) in list(self.pending.items()):
            if now - started > PENDING_TIMEOUT_SEC + delay_ms / 1000.0:
                self.pending.pop(key, None)
                self.last_seen.pop(key, None)
        for key in self.learned:
            if now - self.last_seen.get(key, now) > IDLE_TIMEOUT_SEC:
                heapq.heappush(self.due, (now, "forget", key, 0.0))
        status = {
            "pid": os.getpid(),
            "time": now,
            "learning_delay_ms": delay_ms,
            "max_connections": self.config["max_connections"],
            "pending": len(self.pending),
            "learned": len(self.learned),
            "installs": self.installs,
            "insert_failures": self.insert_failures,
            "deletes": self.deletes,
            "last_learn_ms": self.last_learn_ms,
        }
        with open(self.args.status + ".tmp", "w", encoding="utf-8") as handle:
            json.dump(status, handle)
        os.replace(self.args.status + ".tmp", self.args.status)


def serve(args: argparse.Namespace) -> None:
    interfaces = set(json.loads(args.ports))
    os.makedirs(os.path.dirname(args.config), exist_ok=True)
    os.makedirs(os.path.dirname(args.status), exist_ok=True)
    defaults = {
        "learning_delay_ms": args.learning_delay_ms,
        "max_connections": args.max_connections,
    }
    if not os.path.exists(args.config):
        with open(args.config, "w", encoding="utf-8") as handle:
            json.dump(defaults, handle, indent=2)
    config = read_config(args.config, defaults)
    capture = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
    attach_port_filter(capture, args.vip_port)
    capture.settimeout(0.02)
    learner = _Learner(args, config)
    next_status = 0.0
    while True:
        now = time.time()
        try:
            frame, address = capture.recvfrom(65535)
        except TimeoutError:
            frame, address = b"", ("", 0, 0)
        packet = parse_tcp(frame) if address[0] in interfaces else None
        if packet is not None:
            learner.observe(packet, address[2] == PACKET_OUTGOING, now)
        learner.apply_due(now)
        if now >= learner.next_update:
            learner.rotate_pool(now)
        if now >= next_status:
            next_status = now + 1.0
            learner.refresh(now)


def update(args: argparse.Namespace) -> None:
    """Flip the VIP to the other pool version (a routine DIP pool update)."""
    switch = Switch(args.device_id, OPERATOR_ELECTION_ID)
    try:
        current, target = flip_pool(switch, args.vip, args.vip_port)
        print(
            json.dumps(
                {
                    "ok": True,
                    "from_version": current,
                    "to_version": target,
                    "time": time.time(),
                }
            )
        )
    finally:
        switch.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "update"):
        command = sub.add_parser(name)
        command.add_argument("--device-id", type=int, required=True)
        command.add_argument("--vip", default="20.0.0.1")
        command.add_argument("--vip-port", type=int, default=80)
    sub.choices["serve"].add_argument(
        "--ports", required=True, help="JSON list of dataplane interfaces"
    )
    sub.choices["serve"].add_argument("--learning-delay-ms", type=int, default=5)
    sub.choices["serve"].add_argument("--max-connections", type=int, default=256)
    sub.choices["serve"].add_argument(
        "--update-interval",
        default="60-180",
        help="seconds between routine pool updates, MIN-MAX; 0 disables",
    )
    sub.choices["serve"].add_argument("--config", required=True)
    sub.choices["serve"].add_argument("--status", required=True)
    args = parser.parse_args()
    serve(args) if args.command == "serve" else update(args)


if __name__ == "__main__":
    main()
