"""Pure iperf3 OD-matrix planning and background execution helpers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from nika.utils.parallel import bounded_parallel_map

# iperf3 servers on one destination listen on consecutive ports, one per source.
OD_START_PORT = 5201
# Per-host scratch directory for iperf3 reports and server PID files.
OD_WORKDIR = "/tmp/od-flows"
OUTPUT_MARKER = "@@OD_FLOW"
# Signal a recorded server only while its PID still belongs to our ``timeout``
# wrapper, so a recycled PID never hits an unrelated process on the host.
KILL_OWN_GROUP = (
    'kill_own() { kp=$(cat "$1" 2>/dev/null) && '
    '[ "$(cat /proc/$kp/comm 2>/dev/null)" = timeout ] && kill "$kp"; }; '
)
# iperf3 3.12 waits 30 s for a UDP setup reply lost to congestion; stop such
# clients shortly after the transfer would have ended instead.
CLIENT_GRACE_SEC = 10
# Exec budget for iperf3 setup and teardown on top of the transfer itself.
EXEC_MARGIN_SEC = 30


class _ExecFn(Protocol):
    def __call__(self, node: str, cmd: str, *, timeout: float = 10.0) -> str: ...


@dataclass(frozen=True)
class ODFlow:
    src: str
    dst: str
    port: int
    volume: int

    @property
    def label(self) -> str:
        return f"{self.src}_to_{self.dst}"


def plan_od_flows(od_dicts: dict[str, dict[str, int]]) -> list[ODFlow]:
    """Assign each src != dst pair its own server port on the destination."""
    next_port: dict[str, int] = {}
    flows: list[ODFlow] = []
    for src, dests in od_dicts.items():
        for dst, volume in dests.items():
            if src == dst:
                continue
            port = next_port.get(dst, OD_START_PORT)
            next_port[dst] = port + 1
            flows.append(ODFlow(src, dst, port, volume))
    return flows


def flow_group(flows: list[ODFlow], key: Callable[[ODFlow], str]) -> dict[str, list]:
    groups: dict[str, list[ODFlow]] = {}
    for flow in flows:
        groups.setdefault(key(flow), []).append(flow)
    return groups


def server_start_cmd(
    ports: list[int], server_args: str, lifetime: int, run: str | None
) -> str:
    """Start one-shot servers in the background and wait until they listen.

    ``timeout`` bounds a server whose client never connects, and a server left
    on the same port by an earlier run is replaced, so servers never pile up.
    Reports go to per-run files when ``run`` is set, else they are discarded.
    """
    d = OD_WORKDIR
    plist = " ".join(str(p) for p in ports)
    report = f">{d}/{run}_s_$p.json 2>/dev/null" if run else ">/dev/null 2>&1"
    return (
        f"{KILL_OWN_GROUP}mkdir -p {d}; k=0; for p in {plist}; do "
        f"kill_own {d}/s_$p.pid 2>/dev/null && k=1; "
        'done; [ "$k" = 1 ] && sleep 0.5; '
        f"for p in {plist}; do timeout {lifetime} iperf3 -s -1 -p $p {server_args} "
        f"-J {report} & echo $! >{d}/s_$p.pid; done; "
        "i=0; while [ $i -lt 50 ]; do l=$(ss -ltn); ok=1; "
        f'for p in {plist}; do case "$l" in *":$p "*) ;; *) ok=0;; esac; done; '
        '[ "$ok" = 1 ] && break; i=$((i+1)); sleep 0.1; done'
    )


def server_collect_cmd(ports: list[int], run: str) -> str:
    """Wait briefly for servers to exit, print their reports, and clean up."""
    d = OD_WORKDIR
    plist = " ".join(str(p) for p in ports)
    return (
        f"{KILL_OWN_GROUP}i=0; while [ $i -lt 50 ]; do alive=0; "
        f'for p in {plist}; do kill -0 "$(cat {d}/s_$p.pid 2>/dev/null)" '
        "2>/dev/null && alive=1; done; "
        '[ "$alive" = 0 ] && break; i=$((i+1)); sleep 0.1; done; '
        f"for p in {plist}; do kill_own {d}/s_$p.pid 2>/dev/null; "
        f"echo {OUTPUT_MARKER} $p; cat {d}/{run}_s_$p.json 2>/dev/null; echo; "
        f"rm -f {d}/{run}_s_$p.json {d}/s_$p.pid; done"
    )


def client_cmd(
    flow: ODFlow,
    dst_ip: str,
    *,
    unit: str,
    interval: int,
    udp: bool,
    client_args: str,
) -> str:
    if udp:
        client_args += " -u"
    return (
        f"timeout {interval + CLIENT_GRACE_SEC} "
        f"iperf3 -c {dst_ip} -p {flow.port} -b {flow.volume}{unit} "
        f"-t {interval} {client_args} -l 1472 -J"
    )


def split_marked(output: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in (output or "").splitlines():
        if line.startswith(OUTPUT_MARKER + " "):
            current = sections.setdefault(line[len(OUTPUT_MARKER) + 1 :].strip(), [])
        elif current is not None:
            current.append(line)
    return {key: "\n".join(lines) for key, lines in sections.items()}


def resolve_dst_ips(
    flows: list[ODFlow],
    host_ips: dict[str, str] | None,
    resolve: Callable[[str], str | None],
) -> dict[str, str]:
    ips: dict[str, str] = {}
    for dst in dict.fromkeys(flow.dst for flow in flows):
        ip = (host_ips or {}).get(dst) or resolve(dst)
        if not ip:
            raise ValueError(f"Cannot resolve IP for host {dst!r}")
        ips[dst] = ip
    return ips


def start_servers(
    exec_fn: _ExecFn,
    flows: list[ODFlow],
    server_args: str,
    interval: int,
    run: str | None,
) -> dict[str, list[ODFlow]]:
    by_dst = flow_group(flows, lambda f: f.dst)
    lifetime = interval + 2 * EXEC_MARGIN_SEC

    def start(dst: str) -> str:
        ports = [f.port for f in by_dst[dst]]
        cmd = server_start_cmd(ports, server_args, lifetime, run)
        return exec_fn(dst, cmd, timeout=EXEC_MARGIN_SEC)

    bounded_parallel_map(start, list(by_dst))
    return by_dst


def start_od_flows_background(
    exec_fn: _ExecFn,
    od_dicts: dict[str, dict[str, int]],
    *,
    resolve_ip: Callable[[str], str | None],
    interval: int,
    unit: str,
    udp: bool,
    server_args: str = "",
    client_args: str = "",
    host_ips: dict[str, str] | None = None,
) -> list[str]:
    """Start OD flows without waiting: one exec per host, hosts in parallel."""
    flows = plan_od_flows(od_dicts)
    dst_ips = resolve_dst_ips(flows, host_ips, resolve_ip)
    start_servers(exec_fn, flows, server_args, interval, run=None)
    by_src = flow_group(flows, lambda f: f.src)

    def start_clients(src: str) -> str:
        cmd = " ".join(
            client_cmd(
                f,
                dst_ips[f.dst],
                unit=unit,
                interval=interval,
                udp=udp,
                client_args=client_args,
            )
            + " >/dev/null 2>&1 &"
            for f in by_src[src]
        )
        return exec_fn(src, cmd, timeout=EXEC_MARGIN_SEC)

    bounded_parallel_map(start_clients, list(by_src))
    return [flow.label for flow in flows]
