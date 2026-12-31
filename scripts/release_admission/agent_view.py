"""Agent-view admission checks: what a diagnosing agent reads on the lab.

Two deterministic checks, run by ``python -m scripts.release_admission.matrix``:

- ``agent_view`` (healthy cases) and ``baseline_agent_view`` (the healthy
  lab of a fault case, before inject): read recorded PingMesh samples when
  enabled, the scenario's own probe path, and differential
  probes (IPv4 and IPv6 endpoint mesh, every published DNS name from every
  resolver client, FRR BGP peer state, Kubernetes Warning events), each twice
  ``ROUND_GAP_SEC`` apart. A check that fails in both rounds is something an
  agent would read as a fault on a healthy lab, and fails the stage.
- ``leak_scan`` (fault cases, implemented in ``leak_scan.py``): snapshot the
  state an agent can read on every node right before and right after inject,
  diff them with per-deployment values masked, and fail on an added or changed
  artifact whose name or content names NIKA or the fault, or that is a copy of
  pre-fault state.
"""

from __future__ import annotations

import json
import re
import shlex
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from nika.mcp.gateway.access import NATIVE_CLI_TOOLS
from scripts.release_admission.leak_scan import _machines

Exec = Callable[[str, str, float], str]

ROUND_GAP_SEC = 15.0
# Recorded PingMesh queries ``min_over_time(probe_success[1m])``, so when round
# 1 reports a PingMesh failure, round 2 waits past that 60 s window to record
# an independent observation rather than re-reading the same stale sample.
PINGMESH_WINDOW_GAP_SEC = 65.0
WORKERS = 16
MAX_PING_PAIRS = 400
MAX_DNS_CLIENTS = 6
MAX_DNS_NAMES = 40
MGMT_IFACES = frozenset({"eth0", "mgmt0"})
EVIDENCE_CAP = 40
# Probe groups that list a finding only in the rounds where it appears.
LISTED_ONLY_WHEN_SEEN = frozenset({"pingmesh", "k8s"})
# Seconds of recorded PingMesh history a healthy check needs: three scrapes
# per page of rotated targets, plus the two one-minute latency windows.
PINGMESH_HISTORY_SEC = 125.0


def classify_rounds(
    rounds: list[dict[str, bool | None]], *, missing: bool | None = None
) -> dict[str, str]:
    """Combine per-round check results into holds, violated, flaky, or error.

    ``True`` holds, ``False`` fails, ``None`` could not be measured. A check
    absent from a round reads as ``missing``: ``None`` for checks every round
    runs, ``True`` for findings that are listed only when they appear (a
    PingMesh anomaly, a Warning event).
    """
    keys = sorted({key for result in rounds for key in result})
    outcome: dict[str, str] = {}
    for key in keys:
        values = [result.get(key, missing) for result in rounds]
        if any(value is None for value in values):
            outcome[key] = "error"
        elif all(values):
            outcome[key] = "holds"
        elif not any(values):
            outcome[key] = "violated"
        else:
            outcome[key] = "flaky"
    return outcome


def parse_global_addresses(
    output: str, *, skip: Iterable[str] = ()
) -> dict[int, list[str]]:
    """Global IPv4 and IPv6 addresses from ``ip -o addr show scope global``.

    Lab interfaces (``ethN``) come first, in name order, so the first address
    of a multi-homed node is its ``eth0`` endpoint address (the one PingMesh
    probes) rather than a bridge created inside the node, such as a k3s
    ``cni0``, or whichever interface the kernel numbered first.
    """
    skipped = set(skip) | {"lo"}
    found: dict[int, list[str]] = {4: [], 6: []}
    rows: list[tuple[list[Any], int, str]] = []
    for line in output.splitlines():
        match = re.match(r"\d+:\s+(\S+?)(?:@\S+)?\s+(inet6?)\s+(\S+)", line)
        if not match or match.group(1) in skipped:
            continue
        family = 6 if match.group(2) == "inet6" else 4
        iface = [
            int(part) if part.isdigit() else part
            for part in re.split(r"(\d+)", match.group(1))
        ]
        rows.append((iface, family, match.group(3).split("/")[0]))
    for _, family, address in sorted(
        rows, key=lambda row: (row[0][0] != "eth", row[0], row[1])
    ):
        found[family].append(address)
    return found


def _utc_second(stamp: str) -> str:
    """``2026-12-25T10:00:00.123456Z`` -> ``2026-12-25T10:00:00Z`` for ordering."""
    return re.sub(r"\.\d+(?=Z$)", "", stamp.strip())


# Columns after COUNT that may hold when an event was last seen.
_EVENT_TIME_COLUMNS = (
    "LAST:.lastTimestamp",
    "SERIES:.series.lastObservedTime",
    "EVENT:.eventTime",
    "CREATED:.metadata.creationTimestamp",
)
# A recurring event's series time is the newest, then its last time; eventTime
# and creation time mark its first occurrence.
_EVENT_TIME_ORDER = (1, 0, 2, 3)


def fenced_warning_events(
    output: str, fence_utc: str
) -> tuple[set[str], list[str], int]:
    """Kubernetes Warning events last seen at or after ``fence_utc``.

    ``output`` has one ``NS KIND NAME REASON COUNT LAST [SERIES EVENT CREATED]``
    row per event. Returns the event identities (the first four columns),
    the rows, and how many earlier events were dropped. The k3s apiserver
    keeps events for an hour, so Warnings from cluster startup would otherwise
    fail a lab that has since converged. A Warning that recurs refreshes its
    time and is still counted. An empty fence keeps every event.
    """
    events: set[str] = set()
    rows: list[str] = []
    earlier = 0
    for line in output.splitlines():
        fields = line.split()
        if not fields or line.strip().lower().startswith("no resources found"):
            continue
        times = fields[5:9]
        stamps = [
            times[i]
            for i in _EVENT_TIME_ORDER
            if i < len(times) and times[i] != "<none>"
        ]
        if fence_utc and stamps and _utc_second(stamps[0]) < fence_utc:
            earlier += 1
            continue
        events.add(" ".join(fields[:4]))
        rows.append(" ".join(fields))
    return events, sorted(rows), earlier


def mesh_pairs(nodes: list[str]) -> list[tuple[str, str]]:
    """All ordered pairs, or a deterministic rotation subset above the cap."""
    every = [(a, b) for a in nodes for b in nodes if a != b]
    if len(every) <= MAX_PING_PAIRS:
        return every
    per_source = max(1, MAX_PING_PAIRS // len(nodes))
    return [
        (nodes[i], nodes[(i + k) % len(nodes)])
        for i in range(len(nodes))
        for k in range(1, per_source + 1)
    ]


def ping_batch_command(targets: list[str], family: int) -> str:
    """One exec that pings every target of a source in parallel."""
    flag = "-6 " if family == 6 else ""
    jobs = " ".join(
        f"(o=$(ping {flag}-c 3 -W 1 -q {shlex.quote(t)} 2>&1); "
        f"r=$(printf '%s' \"$o\" | grep -Eo '[0-9]+ (packets )?received' | head -n1); "
        f'echo "@@ {t} ${{r:-none}}") &'
        for t in targets
    )
    return (
        f"command -v ping >/dev/null 2>&1 || {{ echo @@NOTOOL; exit 0; }}; {jobs} wait"
    )


def parse_ping_batch(output: str, targets: list[str]) -> dict[str, bool | None]:
    """Target -> reachable (any echo reply), ``None`` when not measured."""
    if "@@NOTOOL" in output:
        return dict.fromkeys(targets)
    seen: dict[str, bool | None] = {}
    for line in output.splitlines():
        match = re.match(r"@@ (\S+) (?:(\d+) (?:packets )?received|none)", line.strip())
        if match:
            count = match.group(2)
            seen[match.group(1)] = None if count is None else int(count) > 0
    return {target: seen.get(target) for target in targets}


def resolve_batch_command(names: list[str]) -> str:
    jobs = " ".join(
        f"(r=$(getent hosts {shlex.quote(n)} 2>/dev/null | head -n1); "
        f'echo "@@ {n} ${{r:-__NO_ANSWER__}}") &'
        for n in names
    )
    return (
        "command -v getent >/dev/null 2>&1 || { echo @@NOTOOL; exit 0; }; "
        f"{jobs} wait"
    )


def parse_resolve_batch(output: str, names: list[str]) -> dict[str, bool | None]:
    if "@@NOTOOL" in output:
        return dict.fromkeys(names)
    seen: dict[str, bool] = {}
    for line in output.splitlines():
        match = re.match(r"@@ (\S+) (.*)", line.strip())
        if match:
            seen[match.group(1)] = "__NO_ANSWER__" not in match.group(2)
    return {name: seen.get(name) for name in names}


def bgp_peer_states(output: str) -> dict[str, str]:
    """``vrf/peer`` -> state from FRR ``show bgp vrf all summary json``."""
    try:
        data = json.loads(output)
    except (json.JSONDecodeError, TypeError):
        return {}
    states: dict[str, str] = {}

    def walk(node: Any, vrf: str) -> None:
        if not isinstance(node, dict):
            return
        peers = node.get("peers")
        if isinstance(peers, dict):
            for peer, info in peers.items():
                if isinstance(info, dict):
                    states[f"{vrf}/{peer}"] = str(info.get("state", "unknown"))
        for key, value in node.items():
            if key != "peers" and isinstance(value, dict):
                walk(value, vrf if vrf else key)

    if isinstance(data, dict):
        # Single-VRF output has the AFI keys at the top level.
        if any(key.endswith("Unicast") for key in data):
            walk(data, "default")
        else:
            for vrf, body in data.items():
                walk(body, vrf)
    return states


def zone_names(files: dict[str, str]) -> list[str]:
    """Published A/AAAA names from BIND zone files ``{path: text}``."""
    record = re.compile(r"^(\S+)\s+(?:\d+\s+)?(?:IN\s+)?(?:A|AAAA)\s+(\S+)", re.I)
    names: set[str] = set()
    for path, text in sorted(files.items()):
        origin = Path(path).name[3:].rstrip(".")
        if origin in {"root", "0", "127", "255", "empty"}:
            continue
        for line in text.splitlines():
            if line.upper().startswith("$ORIGIN"):
                origin = line.split()[1].rstrip(".")
                continue
            match = record.match(line)
            if not match or line.startswith((";", " ", "\t")):
                continue
            # BIND's stock localhost zones (db.local) publish loopback only.
            if match.group(2).startswith(("127.", "::1")):
                continue
            name = match.group(1)
            if name == "@":
                fqdn = origin
            elif name.endswith("."):
                fqdn = name.rstrip(".")
            else:
                fqdn = f"{name}.{origin}"
            names.add(fqdn)
    ordered = sorted(names)
    if len(ordered) <= MAX_DNS_NAMES:
        return ordered
    step = len(ordered) / MAX_DNS_NAMES
    return sorted(
        {ordered[int(i * step)] for i in range(MAX_DNS_NAMES)} | {ordered[-1]}
    )


def _lab_zone_files(net_env: Any) -> dict[str, str]:
    """Zone files the deployment was built from (Kathara lab filesystem)."""
    files: dict[str, str] = {}
    fs = getattr(getattr(net_env, "lab", None), "fs", None)
    if fs is not None:
        for name in sorted(fs.walk.files()):
            if Path(name).name.startswith("db."):
                try:
                    files[name] = fs.readtext(name)
                except Exception:  # noqa: BLE001 - binary or unreadable file
                    continue
    topology = getattr(net_env, "topology_file", None)
    if topology and Path(topology).is_file():
        for path in Path(topology).parent.rglob("db.*"):
            files[str(path)] = path.read_text(encoding="utf-8", errors="replace")
    return files


def _pmap(func: Callable[[Any], Any], items: list[Any]) -> list[Any]:
    if not items:
        return []
    with ThreadPoolExecutor(min(WORKERS, len(items))) as pool:
        return list(pool.map(func, items))


def _safe_exec(exec_cmd: Exec, node: str, command: str, timeout: float) -> str | None:
    try:
        output = str(exec_cmd(node, command, timeout) or "")
    except Exception:  # noqa: BLE001 - a node that cannot be read is not measured
        return None
    return None if output.startswith("[TIMEOUT]") else output


class AgentViewProbe:
    """Differential probes over one deployed lab, plus the agent's default tools."""

    on_pingmesh_retry: Callable[[float], float | None] | None = None

    def __init__(
        self,
        exec_cmd: Exec,
        *,
        machines: dict[str, Any],
        endpoints: list[str],
        backend: str,
        isolated: Callable[[str, str], bool],
        zone_files: dict[str, str],
        pingmesh: Callable[[], dict[str, Any]] | None = None,
        on_pingmesh_retry: Callable[[float], float | None] | None = None,
        path_probe: Callable[[], dict[str, Any]] | None = None,
        k8s_fence_utc: str = "",
    ) -> None:
        self.exec = exec_cmd
        self.machines = machines
        self.endpoints = [
            n for n in endpoints if not self._caps(n).intersection(NATIVE_CLI_TOOLS)
        ]
        self.backend = backend
        self.isolated = isolated
        self.names = zone_names(zone_files)
        self.pingmesh = pingmesh
        self.on_pingmesh_retry = on_pingmesh_retry
        self.path_probe = path_probe
        self.addresses: dict[str, dict[int, list[str]]] = {}
        self.resolvers: list[str] = []
        # Warning events last seen before this controller time predate the
        # converged lab; ``prepare`` reads it when the caller has none.
        self.k8s_fence_utc = k8s_fence_utc

    def _caps(self, node: str) -> set[str]:
        identity = self.machines.get(node)
        return set(getattr(identity, "capabilities", ()) or ())

    def _k8s_controller(self) -> str | None:
        return k8s_controller(self.machines)

    def prepare(self) -> None:
        controller = self._k8s_controller()
        if controller is not None and not self.k8s_fence_utc:
            self.k8s_fence_utc = read_k8s_fence(self.exec, controller)
        skip = MGMT_IFACES if self.backend == "containerlab" else ()
        outputs = _pmap(
            lambda n: (
                n,
                _safe_exec(
                    self.exec,
                    n,
                    "ip -o addr show scope global 2>/dev/null; echo @@RESOLV; "
                    "cat /etc/resolv.conf 2>/dev/null",
                    20,
                ),
            ),
            self.endpoints,
        )
        for node, output in outputs:
            text = output or ""
            addr_text, _, resolv = text.partition("@@RESOLV")
            self.addresses[node] = parse_global_addresses(addr_text, skip=skip)
            if re.search(r"^nameserver\s", resolv, re.M):
                self.resolvers.append(node)
        self.resolvers = sorted(self.resolvers)[:MAX_DNS_CLIENTS]

    def _ping_round(self, family: int) -> dict[str, bool | None]:
        nodes = [n for n in self.endpoints if self.addresses.get(n, {}).get(family)]
        by_source: dict[str, list[tuple[str, str]]] = {}
        for src, dst in mesh_pairs(nodes):
            by_source.setdefault(src, []).append((dst, self.addresses[dst][family][0]))

        def run(src: str) -> dict[str, bool | None]:
            targets = by_source[src]
            ips = sorted({ip for _, ip in targets})
            output = _safe_exec(self.exec, src, ping_batch_command(ips, family), 40)
            reached = (
                dict.fromkeys(ips) if output is None else parse_ping_batch(output, ips)
            )
            out: dict[str, bool | None] = {}
            for dst, ip in targets:
                value = reached.get(ip)
                if value is not None and self.isolated(src, dst):
                    # A pair the design isolates must stay unreachable.
                    value = not value
                tag = " (isolated by design)" if self.isolated(src, dst) else ""
                out[f"ping{family} {src} -> {dst} {ip}{tag}"] = value
            return out

        merged: dict[str, bool | None] = {}
        for part in _pmap(run, sorted(by_source)):
            merged.update(part)
        return merged

    def _dns_round(self) -> dict[str, bool | None]:
        if not self.names:
            return {}

        def run(node: str) -> dict[str, bool | None]:
            output = _safe_exec(self.exec, node, resolve_batch_command(self.names), 40)
            got = (
                dict.fromkeys(self.names)
                if output is None
                else parse_resolve_batch(output, self.names)
            )
            return {f"dns {node} resolve {name}": got[name] for name in self.names}

        merged: dict[str, bool | None] = {}
        for part in _pmap(run, self.resolvers):
            merged.update(part)
        return merged

    def _bgp_round(self) -> dict[str, bool | None]:
        routers = sorted(
            n
            for n in self.machines
            if "frr" in self._caps(n)
            and not self._caps(n).intersection(NATIVE_CLI_TOOLS)
        )

        def run(node: str) -> dict[str, bool | None]:
            output = _safe_exec(
                self.exec, node, "vtysh -c 'show bgp vrf all summary json'", 20
            )
            if output is None:
                return {f"bgp {node}": None}
            return {
                f"bgp {node} peer {peer} Established": state == "Established"
                for peer, state in bgp_peer_states(output).items()
            }

        merged: dict[str, bool | None] = {}
        for part in _pmap(run, routers):
            merged.update(part)
        return merged

    def _k8s_round(self) -> tuple[dict[str, bool | None], dict[str, Any]]:
        controller = self._k8s_controller()
        if controller is None:
            return {}, {}
        output = _safe_exec(
            self.exec,
            controller,
            "kubectl --request-timeout=20s get events -A --field-selector type=Warning "
            "--no-headers -o custom-columns="
            "NS:.metadata.namespace,KIND:.involvedObject.kind,"
            "NAME:.involvedObject.name,REASON:.reason,COUNT:.count,"
            + ",".join(_EVENT_TIME_COLUMNS)
            + " 2>&1",
            30,
        )
        if output is None or output.lstrip().lower().startswith(
            ("error", "the connection", "unable")
        ):
            return {"k8s warning events readable": None}, {}
        # Keep changing counts and times out of the check identity so a
        # recurring warning still fails both rounds.
        events, rows, earlier = fenced_warning_events(output, self.k8s_fence_utc)
        evidence: dict[str, Any] = {
            "fence_utc": self.k8s_fence_utc,
            "warnings": rows[:EVIDENCE_CAP],
            "warnings_before_fence": earlier,
        }
        if any(e.endswith((" FreeDiskSpaceFailed", " ImageGCFailed")) for e in events):
            pressure = _safe_exec(
                self.exec,
                controller,
                "kubectl --request-timeout=20s get nodes --no-headers "
                "-o 'custom-columns=NAME:.metadata.name,"
                'PRESSURE:.status.conditions[?(@.type=="DiskPressure")].status'
                "' 2>&1",
                30,
            )
            evidence["node_disk_pressure"] = (pressure or "").splitlines()[
                :EVIDENCE_CAP
            ]
        return {
            f"k8s no Warning event: {event}": False for event in sorted(events)
        }, evidence

    def _pingmesh_round(self) -> tuple[dict[str, bool | None], dict[str, Any]]:
        if self.pingmesh is None:
            return {}, {}
        try:
            snapshot = self.pingmesh()
        except Exception as exc:  # noqa: BLE001 - recorded as not measured
            return {"pingmesh ran": None}, {"error": f"{type(exc).__name__}: {exc}"}
        results: dict[str, bool | None] = {
            f"pingmesh {a['type']} {a['source']} -> {a['target']}": False
            for a in snapshot.get("anomalies") or []
        }
        results.update(
            {
                f"pingmesh {a['type']} {a['source']} -> {a['target']}": None
                for a in snapshot.get("unverified") or []
            }
        )
        if snapshot.get("anomalies_omitted"):
            results["pingmesh anomalies omitted"] = False
        summary = dict(snapshot.get("summary") or {})
        summary["anomalies"] = [
            f"{a['type']} {a['source']} -> {a['target']}: {a['detail']}"
            for a in (snapshot.get("anomalies") or [])[:EVIDENCE_CAP]
        ]
        return results, summary

    def run_round(self) -> tuple[dict[str, dict[str, bool | None]], dict[str, Any]]:
        mesh, summary = self._pingmesh_round()
        path: dict[str, bool | None] = {}
        path_evidence: dict[str, Any] = {}
        if self.path_probe is not None:
            try:
                path_evidence = self.path_probe()
            except Exception as exc:  # noqa: BLE001 - recorded as not measured
                path_evidence = {"error": f"{type(exc).__name__}: {exc}"}
            for key in ("ping_ok", "http_ok"):
                if key in path_evidence:
                    path[f"scenario probe path {key}"] = path_evidence[key]
            if "error" in path_evidence:
                path["scenario probe path"] = None
        k8s, warnings = self._k8s_round()
        groups = {
            "pingmesh": mesh,
            "probe_path": path,
            "ping4": self._ping_round(4),
            "ping6": self._ping_round(6),
            "dns": self._dns_round(),
            "bgp": self._bgp_round(),
            "k8s": k8s,
        }
        return groups, {
            "pingmesh_summary": summary,
            "probe_path": path_evidence,
            "k8s": warnings,
        }

    def run(
        self,
        rounds: int = 2,
        *,
        during_gap: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        started = time.monotonic()
        self.prepare()
        per_round: list[dict[str, dict[str, bool | None]]] = []
        extras: list[dict[str, Any]] = []
        gap_used = ROUND_GAP_SEC
        gap_work = during_gap
        round_finished_at = time.time()
        for index in range(rounds):
            if index:
                pingmesh_failed = any(
                    value is False
                    for value in per_round[-1].get("pingmesh", {}).values()
                )
                gap = ROUND_GAP_SEC
                if pingmesh_failed:
                    gap = PINGMESH_WINDOW_GAP_SEC
                    if self.on_pingmesh_retry is not None:
                        retry_gap = self.on_pingmesh_retry(round_finished_at)
                        if retry_gap is not None:
                            gap = max(gap, retry_gap)
                gap_used = max(gap_used, gap)
                gap_started = time.monotonic()
                if gap_work is not None:
                    gap_work()
                    gap_work = None
                remaining = gap - (time.monotonic() - gap_started)
                if remaining > 0:
                    time.sleep(remaining)
            groups, extra = self.run_round()
            round_finished_at = time.time()
            per_round.append(groups)
            extras.append(extra)
        return summarize_agent_view(
            per_round,
            extras,
            endpoints=self.endpoints,
            addresses=self.addresses,
            resolvers=self.resolvers,
            names=self.names,
            round_gap_sec=gap_used,
            duration=time.monotonic() - started,
        )


def k8s_controller(machines: dict[str, Any]) -> str | None:
    """The k3s node that serves ``kubectl``, preferring one named controller."""
    nodes = sorted(
        node
        for node, identity in machines.items()
        if "k3s" in set(getattr(identity, "capabilities", ()) or ())
    )
    return next((n for n in nodes if "controller" in n), None) or (
        nodes[0] if nodes else None
    )


def lab_k8s_fence(net_env: Any) -> str:
    """Read the Warning-event fence on a lab's k3s controller; "" without one."""
    controller = k8s_controller(
        dict(getattr(net_env, "machine_identities", None) or {})
    )
    if controller is None:
        return ""
    runtime = net_env.get_runtime()
    return read_k8s_fence(
        lambda node, command, timeout: runtime.exec(node, command, timeout=timeout),
        controller,
    )


def read_k8s_fence(exec_cmd: Exec, controller: str) -> str:
    """The controller's UTC clock to the second, or "" when it cannot be read."""
    stamp = (
        _safe_exec(exec_cmd, controller, "date -u +%Y-%m-%dT%H:%M:%SZ", 15) or ""
    ).strip()
    return stamp if re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", stamp) else ""


def _live_pingmesh_coverage_sec(session_id: str) -> float:
    """Live ``pingmesh_coverage_window_seconds`` when concurrent labs share the host."""
    try:
        from nika.service.kathara.prometheus_api import prometheus_query_for

        api, _ = session_host_api(session_id)
        rows = prometheus_query_for(
            api, query="max(pingmesh_coverage_window_seconds)", limit=None
        )
        value = float(rows[0]["value"]) if rows else 0.0
        return value if value > 0 else 0.0
    except Exception:  # noqa: BLE001 - fall back to static target count
        return 0.0


def healthy_residence_sec(session_id: str, net_env: Any, minimum: float) -> float:
    """How long a healthy lab runs before its agent view is read.

    With PingMesh, the wait covers both two-rotation latency windows so every
    rotated target page receives at least two scrapes per window and latency is
    verified rather than reported as unverified.
    """
    from nika.telemetry import PINGMESH, telemetry_for_session
    from nika.telemetry.pingmesh import topology_plan
    from nika.telemetry.pingmesh_targets import (
        MAX_TARGET_BUDGET,
        ROTATE_SECONDS,
        all_targets,
        effective_target_budget,
    )
    from nika.utils.session_store import SessionStore

    meta = SessionStore().get_session(session_id)
    if PINGMESH not in telemetry_for_session(meta):
        return minimum
    plan = topology_plan(net_env)
    # Count only the endpoints PingMesh configured. Addresses are assigned at
    # configure time and do not change the target count, so fill placeholders.
    kinds = (((meta or {}).get("metadata") or {}).get("telemetry") or {}).get("kinds")
    configured = ((kinds or {}).get(PINGMESH) or {}).get("versions")
    endpoints = {
        name: {**endpoint, "address": "0.0.0.0", "management": "0.0.0.0"}
        for name, endpoint in plan["endpoints"].items()
        if configured is None or name in configured
    }
    targets = all_targets(endpoints, plan.get("isolation_partitions", []))
    budget = effective_target_budget(
        len(targets),
        max_budget=int(plan.get("max_target_budget") or MAX_TARGET_BUDGET),
    )
    pages = max(1, -(-len(targets) // budget))
    coverage = max(
        float(pages * ROTATE_SECONDS), _live_pingmesh_coverage_sec(session_id)
    )
    history = (
        PINGMESH_HISTORY_SEC if coverage <= ROTATE_SECONDS else 4 * coverage + 15.0
    )
    return max(minimum, history)


def summarize_agent_view(
    per_round: list[dict[str, dict[str, bool | None]]],
    extras: list[dict[str, Any]],
    **context: Any,
) -> dict[str, Any]:
    """Group check outcomes; ``violated`` entries are what fails the stage."""
    names = sorted({name for groups in per_round for name in groups})
    checks: dict[str, int] = {}
    found: dict[str, list[str]] = {"violated": [], "flaky": [], "error": []}
    for name in names:
        outcome = classify_rounds(
            [groups.get(name, {}) for groups in per_round],
            missing=True if name in LISTED_ONLY_WHEN_SEEN else None,
        )
        checks[name] = len(outcome)
        for key, value in outcome.items():
            if value in found:
                found[value].append(key)
    addresses = context.get("addresses") or {}
    return {
        "checks": checks,
        "violated": found["violated"][:EVIDENCE_CAP],
        "violated_count": len(found["violated"]),
        "flaky": found["flaky"][:EVIDENCE_CAP],
        "flaky_count": len(found["flaky"]),
        "error": found["error"][:EVIDENCE_CAP],
        "error_count": len(found["error"]),
        "endpoints": len(context.get("endpoints") or []),
        "ipv4_endpoints": sum(1 for a in addresses.values() if a.get(4)),
        "ipv6_endpoints": sum(1 for a in addresses.values() if a.get(6)),
        "dns_clients": context.get("resolvers") or [],
        "dns_names": len(context.get("names") or []),
        "pingmesh_summary": [extra.get("pingmesh_summary") for extra in extras],
        "k8s": [extra.get("k8s") for extra in extras],
        "probe_path": [extra.get("probe_path") for extra in extras],
        "rounds": len(per_round),
        "round_gap_sec": context.get("round_gap_sec", ROUND_GAP_SEC),
        "duration_sec": round(float(context.get("duration") or 0), 1),
    }


def session_host_api(session_id: str) -> tuple[Any, dict[str, Any]]:
    """The host API and session metadata the agent's MCP tools use."""
    from nika.runtime.factory import resolve_backend
    from nika.service.lab.host_api import create_host_api
    from nika.utils.session_store import SessionStore

    meta = SessionStore().get_session(session_id)
    lab_name = str(
        meta.get("lab_name")
        or (meta.get("scenario_params") or {}).get("lab_name")
        or ""
    )
    api = create_host_api(
        lab_name=lab_name, backend=resolve_backend(meta), session_meta=meta
    )
    return api, meta


def run_agent_view(
    session_id: str,
    net_env: Any,
    scenario: str,
    topo_size: str,
    *,
    during_gap: Callable[[], None] | None = None,
    k8s_fence_utc: str = "",
) -> dict[str, Any]:
    """Run the healthy agent-view probes on a deployed session."""
    from nika.net_env.net_env_pool import get_probe_path
    from nika.net_env.probe_intent import ProbeIntent
    from nika.service.pingmesh.baseline import (
        capture_latency_baseline,
        latency_window_start,
    )
    from nika.service.pingmesh.recorded import pingmesh_window_sec, recorded_mesh
    from nika.telemetry import PINGMESH, telemetry_for_session
    from nika.telemetry.pingmesh import topology_plan
    from nika.validation.symptom.probe import run_probe_snapshot

    api, meta = session_host_api(session_id)
    runtime = net_env.get_runtime()
    intent = ProbeIntent.from_metadata(meta.get("metadata"))
    mesh_enabled = PINGMESH in telemetry_for_session(meta)
    baselines = (
        capture_latency_baseline(api, meta["session_dir"], intent)
        if mesh_enabled
        else {}
    )
    window_start = (
        latency_window_start(meta.get("session_dir")) if mesh_enabled else None
    )
    outcomes_after = window_start
    isolated = intent.isolation_matcher() if intent else (lambda _a, _b: False)

    def pingmesh() -> dict[str, Any]:
        return recorded_mesh(
            api,
            intent=intent,
            baselines=baselines,
            after=window_start,
            outcomes_after=outcomes_after,
        )

    def on_pingmesh_retry(failed_round_ended_at: float) -> float:
        nonlocal outcomes_after
        outcomes_after = failed_round_ended_at
        # Wait one full target rotation plus one scrape interval so every page
        # records a fresh post-round sample instead of re-reading round 1.
        coverage_sec = pingmesh_window_sec(api) / 2.0
        return max(PINGMESH_WINDOW_GAP_SEC, coverage_sec + 20.0)

    bgp_mode = getattr(net_env, "bgp_mode", None)
    path = get_probe_path(
        scenario,
        topo_size=topo_size or "s",
        deploy_overrides={"bgp_mode": bgp_mode} if bgp_mode else None,
        net_env=net_env,
    )

    def path_probe() -> dict[str, Any]:
        out: dict[str, Any] = {}
        if path is None:
            return out
        if path.dst_ip:
            out["ping_ok"] = run_probe_snapshot(runtime, "path_ping", path).ping_ok
        if path.http_url:
            out["http_ok"] = run_probe_snapshot(runtime, "path_http", path).http_ok
        out["path"] = {"src": path.src_host, "dst": path.dst_ip, "url": path.http_url}
        return out

    probe = AgentViewProbe(
        lambda node, command, timeout: runtime.exec(node, command, timeout=timeout),
        machines=_machines(net_env, runtime),
        endpoints=topology_plan(net_env)["endpoints"],
        backend=runtime.backend,
        isolated=isolated,
        zone_files=_lab_zone_files(net_env),
        pingmesh=pingmesh if mesh_enabled else None,
        on_pingmesh_retry=on_pingmesh_retry if mesh_enabled else None,
        path_probe=path_probe if path is not None else None,
        k8s_fence_utc=k8s_fence_utc,
    )
    result = probe.run(during_gap=during_gap)
    result["probe_intent"] = intent.model_dump(mode="json") if intent else None
    result["pingmesh_enabled"] = mesh_enabled
    result["pingmesh_calibrated_paths"] = sum(
        value is not None for value in baselines.values()
    )
    return result
