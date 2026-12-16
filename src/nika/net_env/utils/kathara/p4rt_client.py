"""P4Runtime client, P4Info index, entity builders, and write logging."""

from __future__ import annotations

import ipaddress
import json
import os
import queue
import threading
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import p4.config.v1.p4info_pb2 as p4info_pb2
    import p4.v1.p4runtime_pb2 as p4runtime_pb2

TABLE_IPV4 = "ipv4_lpm"
ACTION_FWD = "ipv4_forward"
PROFILE = "ecmp_selector"
COUNTER_INGRESS = "ingress_port_counter"
COUNTER_EGRESS = "egress_port_counter"
ELECTION_LOW = 1
LOG_PATH = "/var/log/p4rt/controller.log"


def load_json(path: str) -> Any:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def load_p4info(path: str) -> p4info_pb2.P4Info:
    import p4.config.v1.p4info_pb2 as p4info_pb2
    from google.protobuf import text_format

    info = p4info_pb2.P4Info()
    with open(path, encoding="utf-8") as handle:
        text_format.Parse(handle.read(), info)
    return info


def _short(name: str) -> str:
    return name.rsplit(".", 1)[-1]


class P4InfoIndex:
    def __init__(self, p4info: p4info_pb2.P4Info):
        self.p4info = p4info
        self.tables = {_short(t.preamble.name): t for t in p4info.tables}
        self.actions = {_short(a.preamble.name): a for a in p4info.actions}
        self.profiles = {_short(p.preamble.name): p for p in p4info.action_profiles}
        self.counters = {_short(c.preamble.name): c for c in p4info.counters}
        self.registers = {_short(r.preamble.name): r for r in p4info.registers}

    def table_id(self, name: str) -> int:
        return int(self.tables[name].preamble.id)

    def action_id(self, name: str) -> int:
        return int(self.actions[name].preamble.id)

    def profile_id(self, name: str) -> int:
        return int(self.profiles[name].preamble.id)

    def counter_id(self, name: str) -> int:
        return int(self.counters[name].preamble.id)

    def register_id(self, name: str) -> int:
        return int(self.registers[name].preamble.id)

    def match_field(self, table: str, field: str) -> p4info_pb2.MatchField:
        want = _short(field)
        for item in self.tables[table].match_fields:
            if _short(item.name) == want or item.name.endswith(field):
                return item
        raise KeyError(f"match field {field} not in {table}")

    def action_param(self, action: str, param: str) -> p4info_pb2.Action.Param:
        for item in self.actions[action].params:
            if item.name == param:
                return item
        raise KeyError(f"param {param} not in {action}")

    def pipeline_name(self) -> str:
        return self.p4info.pkg_info.name or "unknown"


def encode_mac(mac: str) -> bytes:
    return bytes(int(part, 16) for part in mac.split(":"))


def encode_ipv4(addr: str) -> bytes:
    return ipaddress.IPv4Address(addr).packed


def encode_u(value: int, bitwidth: int) -> bytes:
    nbytes = (bitwidth + 7) // 8
    return int(value).to_bytes(nbytes, "big")


def decode_mac(raw: bytes) -> str:
    raw = raw[-6:]
    return ":".join(f"{b:02x}" for b in raw)


def decode_u(raw: bytes) -> int:
    return int.from_bytes(raw, "big") if raw else 0


def decode_prefix(value: bytes, prefix_len: int) -> str:
    padded = value.ljust(4, b"\x00")[:4]
    return f"{ipaddress.IPv4Address(padded)}/{prefix_len}"


class SwitchClient:
    def __init__(self, address: str, device_id: int):
        import grpc
        from p4.v1 import p4runtime_pb2_grpc

        self.address = address
        self.device_id = device_id
        self._requests: queue.Queue = queue.Queue()
        self._arbitration = threading.Event()
        self._arbitration_error: str | None = None
        self._listener: threading.Thread | None = None
        self.channel = grpc.insecure_channel(address)
        try:
            self.stub = p4runtime_pb2_grpc.P4RuntimeStub(self.channel)
            self.stream = self.stub.StreamChannel(self._iter_requests())
            self._listener = threading.Thread(target=self._listen, daemon=True)
            self._listener.start()
            self._become_master()
        except BaseException:
            self.close()
            raise

    def _iter_requests(self):
        while True:
            item = self._requests.get()
            if item is None:
                return
            yield item

    def _listen(self) -> None:
        import grpc

        try:
            for msg in self.stream:
                if msg.HasField("arbitration"):
                    status = msg.arbitration.status
                    if status.code != 0:
                        self._arbitration_error = (
                            f"arbitration lost: code={status.code} {status.message}"
                        )
                    self._arbitration.set()
        except grpc.RpcError as exc:
            self._arbitration_error = str(exc)
            self._arbitration.set()

    def _become_master(self) -> None:
        import p4.v1.p4runtime_pb2 as p4runtime_pb2

        req = p4runtime_pb2.StreamMessageRequest()
        req.arbitration.device_id = self.device_id
        req.arbitration.election_id.high = 0
        req.arbitration.election_id.low = ELECTION_LOW
        self._requests.put(req)
        if not self._arbitration.wait(timeout=10):
            raise TimeoutError(f"P4Runtime arbitration timeout on {self.address}")
        if self._arbitration_error:
            raise RuntimeError(self._arbitration_error)

    def set_pipeline(self, p4info: p4info_pb2.P4Info, device_config: bytes) -> None:
        import p4.v1.p4runtime_pb2 as p4runtime_pb2

        req = p4runtime_pb2.SetForwardingPipelineConfigRequest()
        req.device_id = self.device_id
        req.election_id.high = 0
        req.election_id.low = ELECTION_LOW
        req.action = p4runtime_pb2.SetForwardingPipelineConfigRequest.VERIFY_AND_COMMIT
        req.config.p4info.CopyFrom(p4info)
        req.config.p4_device_config = device_config
        req.config.cookie.cookie = 1
        self.stub.SetForwardingPipelineConfig(req, timeout=30)

    def get_pipeline(self) -> dict[str, Any]:
        import grpc
        import p4.v1.p4runtime_pb2 as p4runtime_pb2

        req = p4runtime_pb2.GetForwardingPipelineConfigRequest()
        req.device_id = self.device_id
        req.response_type = (
            p4runtime_pb2.GetForwardingPipelineConfigRequest.P4INFO_AND_COOKIE
        )
        try:
            resp = self.stub.GetForwardingPipelineConfig(req, timeout=10)
        except grpc.RpcError as exc:
            return {"ok": False, "error": str(exc)}
        name = resp.config.p4info.pkg_info.name or ""
        cookie = int(resp.config.cookie.cookie)
        return {
            "ok": True,
            "pipeline_name": name,
            "cookie": cookie,
            "table_count": len(resp.config.p4info.tables),
            "tables": sorted(t.preamble.name for t in resp.config.p4info.tables),
        }

    def write(
        self,
        updates: list[p4runtime_pb2.Update],
        atomic: p4runtime_pb2.WriteRequest.Atomicity,
    ) -> None:
        import p4.v1.p4runtime_pb2 as p4runtime_pb2

        req = p4runtime_pb2.WriteRequest()
        req.device_id = self.device_id
        req.election_id.high = 0
        req.election_id.low = ELECTION_LOW
        req.atomicity = atomic
        req.updates.extend(updates)
        self.stub.Write(req, timeout=30)

    def read_entities(
        self, *builders: p4runtime_pb2.Entity
    ) -> list[p4runtime_pb2.Entity]:
        import grpc
        import p4.v1.p4runtime_pb2 as p4runtime_pb2

        req = p4runtime_pb2.ReadRequest(device_id=self.device_id)
        req.entities.extend(builders)
        entities = []
        try:
            for resp in self.stub.Read(req, timeout=30):
                entities.extend(resp.entities)
        except grpc.RpcError as exc:
            if (
                "Invalid P4 id" in str(exc)
                or exc.code() == grpc.StatusCode.UNIMPLEMENTED
            ):
                return []
            raise
        return entities

    def close(self) -> None:
        self._requests.put(None)
        self.channel.close()
        if self._listener is not None and self._listener.is_alive():
            self._listener.join(timeout=1)


def _update(entity: p4runtime_pb2.Entity, kind: str) -> p4runtime_pb2.Update:
    import p4.v1.p4runtime_pb2 as p4runtime_pb2

    update_types = {
        "INSERT": p4runtime_pb2.Update.INSERT,
        "MODIFY": p4runtime_pb2.Update.MODIFY,
        "DELETE": p4runtime_pb2.Update.DELETE,
    }
    update = p4runtime_pb2.Update()
    update.type = update_types[kind]
    update.entity.CopyFrom(entity)
    return update


def _encode_value(value: int | str, bitwidth: int) -> bytes:
    if isinstance(value, str) and "." in value:
        return encode_ipv4(value)
    if isinstance(value, str) and ":" in value:
        return encode_mac(value)
    return encode_u(int(value), bitwidth)


def _fwd_action(index: P4InfoIndex, src_mac: str, dst_mac: str, port: int):
    import p4.v1.p4runtime_pb2 as p4runtime_pb2

    action = p4runtime_pb2.Action()
    action.action_id = index.action_id(ACTION_FWD)
    for name, raw in (
        ("srcAddr", encode_mac(src_mac)),
        ("dstAddr", encode_mac(dst_mac)),
        ("port", encode_u(port, 9)),
    ):
        param = action.params.add()
        param.param_id = index.action_param(ACTION_FWD, name).id
        param.value = raw
    return action


def member_entity(index: P4InfoIndex, member: dict[str, Any], *, kind: str = "INSERT"):
    import p4.v1.p4runtime_pb2 as p4runtime_pb2

    entity = p4runtime_pb2.Entity()
    item = entity.action_profile_member
    item.action_profile_id = index.profile_id(PROFILE)
    item.member_id = int(member["member_id"])
    if kind != "DELETE":
        item.action.CopyFrom(
            _fwd_action(
                index, member["src_mac"], member["dst_mac"], int(member["port"])
            )
        )
    return _update(entity, kind)


def group_entity(index: P4InfoIndex, group: dict[str, Any], *, kind: str = "INSERT"):
    import p4.v1.p4runtime_pb2 as p4runtime_pb2

    entity = p4runtime_pb2.Entity()
    item = entity.action_profile_group
    item.action_profile_id = index.profile_id(PROFILE)
    item.group_id = int(group["group_id"])
    if kind != "DELETE":
        for member_id in group["member_ids"]:
            mem = item.members.add()
            mem.member_id = int(member_id)
            mem.weight = 1
    return _update(entity, kind)


def lpm_entity(index: P4InfoIndex, entry: dict[str, Any], *, kind: str = "INSERT"):
    import p4.config.v1.p4info_pb2 as p4info_pb2
    import p4.v1.p4runtime_pb2 as p4runtime_pb2

    network = ipaddress.IPv4Network(entry["prefix"], strict=False)
    entity = p4runtime_pb2.Entity()
    table = entity.table_entry
    table.table_id = index.table_id(TABLE_IPV4)
    mf = table.match.add()
    field = index.match_field(TABLE_IPV4, "dstAddr")
    mf.field_id = field.id
    if field.match_type == p4info_pb2.MatchField.TERNARY:
        mf.ternary.value = encode_ipv4(str(entry.get("value", network.network_address)))
        mf.ternary.mask = encode_ipv4(str(entry.get("mask", network.netmask)))
        table.priority = network.prefixlen + 1
    else:
        mf.lpm.value = encode_ipv4(str(network.network_address))
        mf.lpm.prefix_len = int(network.prefixlen)
    if kind != "DELETE":
        table.action.action_profile_group_id = int(entry["group_id"])
    return _update(entity, kind)


def table_entity(
    index: P4InfoIndex,
    table_name: str,
    *,
    match: dict[str, int | str] | None = None,
    action: str | None = None,
    params: dict[str, int | str] | None = None,
    default: bool = False,
    priority: int = 0,
    kind: str = "INSERT",
):
    """Build one direct table entry.

    Keys are ints, dotted IPv4, ``a.b.c.d/len`` (LPM) or ``value&&&mask``
    (ternary, which also needs a *priority*).
    """
    import p4.v1.p4runtime_pb2 as p4runtime_pb2

    entity = p4runtime_pb2.Entity()
    entry = entity.table_entry
    entry.table_id = index.table_id(table_name)
    entry.is_default_action = bool(default)
    entry.priority = int(priority)
    for field, value in (match or {}).items():
        mf = entry.match.add()
        match_field = index.match_field(table_name, field)
        mf.field_id = match_field.id
        width = match_field.bitwidth
        if isinstance(value, str) and "&&&" in value:
            raw_value, raw_mask = value.split("&&&")
            mf.ternary.value = _encode_value(raw_value, width)
            mf.ternary.mask = _encode_value(raw_mask, width)
        elif isinstance(value, str) and "/" in value:
            network = ipaddress.IPv4Network(value, strict=False)
            mf.lpm.value = encode_ipv4(str(network.network_address))
            mf.lpm.prefix_len = int(network.prefixlen)
        else:
            mf.exact.value = _encode_value(value, width)
    if action is not None and kind != "DELETE":
        entry.action.action.action_id = index.action_id(action)
        for name, value in (params or {}).items():
            param = entry.action.action.params.add()
            definition = index.action_param(action, name)
            param.param_id = definition.id
            param.value = _encode_value(value, definition.bitwidth)
    return _update(entity, kind)


def build_update(index: P4InfoIndex, spec: dict[str, Any]) -> p4runtime_pb2.Update:
    """Turn one JSON update description into a P4Runtime ``Update``."""
    kind = str(spec.get("type", "INSERT")).upper()
    if "member" in spec:
        return member_entity(index, spec["member"], kind=kind)
    if "group" in spec:
        return group_entity(index, spec["group"], kind=kind)
    if "lpm" in spec:
        return lpm_entity(index, spec["lpm"], kind=kind)
    return table_entity(
        index,
        spec["table"],
        match=spec.get("match"),
        action=spec.get("action"),
        params=spec.get("params"),
        default=bool(spec.get("default")),
        priority=int(spec.get("priority") or 0),
        kind=kind,
    )


def write_updates(
    client: SwitchClient,
    updates: list[p4runtime_pb2.Update],
    atomicity: str = "CONTINUE_ON_ERROR",
) -> list[dict[str, str]]:
    """Send one Write and return the per-update status the device reports."""
    import grpc
    import p4.v1.p4runtime_pb2 as p4runtime_pb2
    from google.rpc import code_pb2, status_pb2

    statuses = [{"code": "OK", "message": ""} for _ in updates]
    if not updates:
        return statuses
    atomicities = {
        "CONTINUE_ON_ERROR": p4runtime_pb2.WriteRequest.CONTINUE_ON_ERROR,
        "ROLLBACK_ON_ERROR": p4runtime_pb2.WriteRequest.ROLLBACK_ON_ERROR,
        "DATAPLANE_ATOMIC": p4runtime_pb2.WriteRequest.DATAPLANE_ATOMIC,
    }
    try:
        client.write(updates, atomicities[atomicity])
    except grpc.RpcError as exc:
        details = [
            status_pb2.Status.FromString(item.value).details
            for item in exc.trailing_metadata() or ()
            if item.key == "grpc-status-details-bin"
        ]
        if not details or len(details[0]) != len(updates):
            code = exc.code().name if exc.code() else "UNKNOWN"
            for status in statuses:
                status.update(code=code, message=str(exc.details() or ""))
            return statuses
        for status, detail in zip(statuses, details[0], strict=True):
            error = p4runtime_pb2.Error()
            detail.Unpack(error)
            status.update(
                code=code_pb2.Code.Name(error.canonical_code),
                message=error.message,
            )
    return statuses


def describe_update(index: P4InfoIndex, update: p4runtime_pb2.Update) -> str:
    """One-line, human-readable form of an update for the controller log."""
    import p4.v1.p4runtime_pb2 as p4runtime_pb2

    kind = p4runtime_pb2.Update.Type.Name(update.type)
    entity = update.entity
    if entity.HasField("action_profile_member"):
        item = entity.action_profile_member
        params = {p.param_id: p.value for p in item.action.params}
        port = decode_u(params.get(index.action_param(ACTION_FWD, "port").id, b""))
        dst = decode_mac(params.get(index.action_param(ACTION_FWD, "dstAddr").id, b""))
        return f"{kind} action_profile_member member_id={item.member_id} port={port} dst_mac={dst}"
    if entity.HasField("action_profile_group"):
        item = entity.action_profile_group
        members = [int(m.member_id) for m in item.members]
        return f"{kind} action_profile_group group_id={item.group_id} members={members}"
    if entity.HasField("packet_replication_engine_entry"):
        session = entity.packet_replication_engine_entry.clone_session_entry
        ports = [r.egress_port for r in session.replicas]
        return f"{kind} clone_session session_id={session.session_id} ports={ports}"
    entry = entity.table_entry
    names = {int(t.preamble.id): t for t in index.p4info.tables}
    table = names.get(int(entry.table_id))
    fields = {int(f.id): _short(f.name) for f in table.match_fields} if table else {}
    keys = []
    for mf in entry.match:
        name = fields.get(int(mf.field_id), str(mf.field_id))
        if mf.HasField("lpm"):
            keys.append(f"{name}={decode_prefix(mf.lpm.value, mf.lpm.prefix_len)}")
        elif mf.HasField("exact"):
            keys.append(f"{name}={decode_u(mf.exact.value)}")
    if entry.is_default_action:
        keys.append("default")
    which = entry.action.WhichOneof("type")
    if which == "action_profile_group_id":
        target = f"group_id={entry.action.action_profile_group_id}"
    elif which == "action":
        actions = {int(a.preamble.id): a for a in index.p4info.actions}
        action = actions.get(int(entry.action.action.action_id))
        target = _short(action.preamble.name) if action else "action"
    else:
        target = "-"
    table_name = _short(table.preamble.name) if table else str(entry.table_id)
    return f"{kind} table_entry {table_name} {' '.join(keys)} -> {target}"


def _log(lines: list[str]) -> None:
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as handle:
            for line in lines:
                handle.write(line + "\n")
    except OSError:
        # A log failure must not trigger a retry of an already applied write.
        pass


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def controller_write(
    client: SwitchClient,
    index: P4InfoIndex,
    device: str,
    updates: list[p4runtime_pb2.Update],
    atomicity: str = "CONTINUE_ON_ERROR",
) -> list[dict[str, str]]:
    """Write *updates* and record the request and its outcome in the log."""
    statuses = write_updates(client, updates, atomicity)
    failed = sum(1 for status in statuses if status["code"] != "OK")
    stamp = _now()
    lines = [
        f"{stamp} Write device={device} device_id={client.device_id} "
        f"election_id={ELECTION_LOW} atomicity={atomicity} "
        f"updates={len(updates)} failed={failed}"
    ]
    for position, (update, status) in enumerate(zip(updates, statuses, strict=True)):
        outcome = status["code"]
        if status["message"]:
            outcome += f" ({status['message']})"
        lines.append(
            f"{stamp}   [{position}] {describe_update(index, update)}: {outcome}"
        )
    _log(lines)
    return statuses


def connect(switch: dict[str, Any]) -> SwitchClient:
    return SwitchClient(switch["address"], int(switch["device_id"]))
