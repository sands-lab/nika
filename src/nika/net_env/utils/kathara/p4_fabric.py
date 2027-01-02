"""BMv2 switches and the P4Runtime manager on their controller (``fabric_mgr``)."""

from __future__ import annotations

import io
import json
import tarfile
import time
import uuid
from pathlib import Path
from typing import Any, Protocol

from nika.net_env.utils.kathara.docker_files.docker_images import nika_image
from nika.probes.exec import process_running
from nika.runtime.base import LabRuntime
from nika.utils.parallel import bounded_parallel_map

SWITCH_IMAGE = nika_image("p4")

# Four workers can return 24 full-size datagrams each in one fan-in.
ENDPOINT_PORT_RATE = "20mbit"
ENDPOINT_PORT_BURST = "2kb"
ENDPOINT_QUEUE_LIMIT = "256kb"
# Widen BMv2's 64-packet default queue so endpoint TBF qdiscs own buffering.
BMV2_QUEUE_DEPTH = 512

FABRIC_DIR = "/tmp/p4_fabric"
MANAGER_DIR = "/opt/p4rt"
MANAGER = f"{MANAGER_DIR}/p4rt_manager.py"
INTENT_PATH = f"{FABRIC_DIR}/intent.json"
P4INFO_PATH = f"{FABRIC_DIR}/fabric.p4info.txt"
JSON_PATH = f"{FABRIC_DIR}/fabric.json"
# INT reports on the collector of a fabric that exports in-band telemetry.
INT_REPORTS = "/var/lib/int-collector/int_reports.jsonl"


def switch_exec(runtime: LabRuntime, host: str, cmd: str, timeout: float = 60.0) -> str:
    return runtime.exec(host, cmd, timeout=timeout)


def copy_from_switch(runtime: LabRuntime, host: str, src_path: str) -> bytes:
    container = runtime.get_container(host)
    stream, _stat = container.get_archive(src_path)
    buf = io.BytesIO()
    for chunk in stream:
        buf.write(chunk)
    buf.seek(0)
    with tarfile.open(fileobj=buf, mode="r") as tar:
        member = tar.next()
        if member is None:
            raise RuntimeError(f"empty archive for {host}:{src_path}")
        handle = tar.extractfile(member)
        if handle is None:
            raise RuntimeError(f"missing file {host}:{src_path}")
        return handle.read()


def copy_into_switch(
    runtime: LabRuntime, host: str, dest_path: str, content: bytes
) -> None:
    container = runtime.get_container(host)
    parent = str(Path(dest_path).parent)
    name = Path(dest_path).name
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name=name)
        info.size = len(content)
        info.mtime = int(time.time())
        tar.addfile(info, io.BytesIO(content))
    buf.seek(0)
    container.put_archive(parent, buf.getvalue())


# Manager runs per call, and the pause between them, on non-JSON output.
MANAGER_ATTEMPTS = 3
MANAGER_RETRY_DELAY_SEC = 3.0


def parse_json_output(raw: str) -> dict[str, Any] | None:
    """Return the last one-line JSON object in a command's merged output."""
    for line in reversed(raw.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def run_manager(
    runtime: LabRuntime,
    *args: str,
    timeout: float = 90.0,
    p4info: str = P4INFO_PATH,
    json_path: str = JSON_PATH,
) -> dict[str, Any]:
    """Run the controller's manager and return its JSON reply.

    The arguments travel in a request file that is unlinked before the
    manager starts, so neither the process list nor the controller's
    filesystem shows which switch a check reads.
    """
    argv = ["--intent", INTENT_PATH, "--p4info", p4info, "--json", json_path, *args]
    raw = ""
    # A P4Runtime call can fail transiently (e.g. a Read deadline on a busy
    # host); the manager then exits with a traceback instead of JSON.
    for attempt in range(MANAGER_ATTEMPTS):
        if attempt:
            time.sleep(MANAGER_RETRY_DELAY_SEC)
        request = f"{FABRIC_DIR}/.req-{uuid.uuid4().hex[:12]}"
        copy_into_switch(
            runtime, "fabric_mgr", request, ("\n".join(argv) + "\n").encode()
        )
        # The exec timeout only abandons the caller's thread. Bound the manager
        # in the container too, so a stale run cannot keep the P4Runtime
        # primary election while the next attempt starts.
        limit = max(5, int(timeout) - 5)
        cmd = (
            f"exec 3<{request}; rm -f {request}; "
            f"timeout -k 3 {limit} python3 {MANAGER} @/dev/fd/3"
        )
        raw = switch_exec(runtime, "fabric_mgr", cmd, timeout=timeout)
        payload = parse_json_output(raw)
        if payload is not None:
            return payload
    raise RuntimeError(f"fabric manager returned non-JSON: {raw[-800:]}")


def load_intent(runtime: LabRuntime) -> dict[str, Any]:
    return json.loads(copy_from_switch(runtime, "fabric_mgr", INTENT_PATH).decode())


_COMPILE_OK = "__P4C_COMPILE_OK"


def compile_pipeline_cmd(program: str, p4info_name: str, json_name: str) -> str:
    """Build the remote p4c command. Skip same-path ``cp`` (GNU cp exits 1)."""
    base = Path(program).name
    dest = f"/tmp/{base}"
    stage = "true" if program == dest else f"cp {program} {dest}"
    inner = (
        f"{stage} && cd /tmp && "
        f"(p4c --std p4-16 --p4runtime-files {p4info_name} {base} "
        f"|| p4c-bm2-ss --std p4-16 --p4runtime-files {p4info_name} "
        f"-o {json_name} {base}) && test -f {json_name} && test -f {p4info_name} "
        f"&& echo {_COMPILE_OK}"
    )
    return f"({inner}) 2>&1"


def compile_pipeline_on_switch(
    runtime: LabRuntime,
    switch: str,
    program: str,
    p4info_name: str,
    json_name: str,
) -> None:
    compile_cmd = compile_pipeline_cmd(program, p4info_name, json_name)
    output = switch_exec(runtime, switch, compile_cmd, timeout=180)
    if _COMPILE_OK not in output:
        raise RuntimeError(f"p4c failed on {switch} for {program}: {output[-800:]}")


def compile_pipeline(
    runtime: LabRuntime, switch: str, source: Path, stem: str
) -> tuple[bytes, bytes]:
    """Compile *source* on *switch* and return its (P4Info, BMv2 JSON).

    The source and build outputs are staged under /tmp only for the build
    and removed afterwards; the controller keeps the compiled artifacts.
    """
    program = f"/tmp/{stem}.p4"
    copy_into_switch(runtime, switch, program, source.read_bytes())
    try:
        compile_pipeline_on_switch(
            runtime, switch, program, f"{stem}.p4info.txt", f"{stem}.json"
        )
        p4info = copy_from_switch(runtime, switch, f"/tmp/{stem}.p4info.txt")
        device_json = copy_from_switch(runtime, switch, f"/tmp/{stem}.json")
    finally:
        switch_exec(
            runtime,
            switch,
            f"rm -f {program} /tmp/{stem}.p4i /tmp/{stem}.json /tmp/{stem}.p4info.txt",
            timeout=20,
        )
    return p4info, device_json


class _Fabric(Protocol):
    def fabric_switches(self) -> list[str]: ...


def wait_for_switch_grpc(
    runtime: LabRuntime, model: _Fabric, timeout_sec: float
) -> None:
    deadline = time.time() + timeout_sec
    pending = list(model.fabric_switches())
    while pending and time.time() < deadline:
        ready = bounded_parallel_map(
            lambda name: (
                name,
                process_running(runtime, name, "simple_switch_grpc"),
            ),
            pending,
        )
        pending = [name for name, ok in ready if not ok]
        if pending:
            time.sleep(2)
    if pending:
        raise RuntimeError(f"simple_switch_grpc not ready on {pending}")


def configure_switch_queues(runtime: LabRuntime, model: _Fabric) -> None:
    """Widen BMv2's internal egress queues so endpoint TBF qdiscs own buffering."""
    cmd = (
        f"printf 'set_queue_depth {BMV2_QUEUE_DEPTH}\\n' "
        "| simple_switch_CLI >/dev/null 2>&1 || true"
    )
    bounded_parallel_map(
        lambda name: switch_exec(runtime, name, cmd, timeout=15),
        list(model.fabric_switches()),
    )


def switch_startup(
    ports: list,
    device_id: int,
    oob_eth: int,
    oob_ip: str,
    *,
    extra_interfaces: str = "",
) -> list[str]:
    cmds = [
        "sysctl -w net.ipv6.conf.all.disable_ipv6=1 || true",
        "sysctl -w net.ipv4.conf.all.arp_ignore=8",
        "sysctl -w net.ipv4.conf.default.arp_ignore=8",
    ]
    port_args: list[str] = []
    for port in ports:
        eth = port.name
        cmds.append(f"ip link set {eth} address {port.mac}")
        cmds.append(f"ip link set {eth} up")
        if port.role in {"host", "client", "service"}:
            cmds.append(
                f"tc qdisc replace dev {eth} root tbf rate {ENDPOINT_PORT_RATE} "
                f"burst {ENDPOINT_PORT_BURST} limit {ENDPOINT_QUEUE_LIMIT}"
            )
        port_args.append(f"-i {port.bmv2_port}@{eth}")
    cmds.append(f"ip addr add {oob_ip}/16 dev eth{oob_eth}")
    cmds.append(f"ip link set eth{oob_eth} up")
    iface = " ".join([*port_args, extra_interfaces]).strip()
    cmds.append(
        f"simple_switch_grpc {iface} --device-id {device_id} "
        f"--no-p4 -- --grpc-server-addr 0.0.0.0:9559 >/dev/null 2>&1 &"
    )
    cmds.append(
        "for i in $(seq 1 30); do pgrep -f '[s]imple_switch_grpc' && break; sleep 1; done"
    )
    return cmds
