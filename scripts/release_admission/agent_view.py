"""Agent-view admission checks: what a diagnosing agent reads on the lab.

Two deterministic checks, run by ``python -m scripts.release_admission.matrix``:

- ``agent_view`` (healthy cases) and ``baseline_agent_view`` (the healthy
  lab of a fault case, before inject): read recorded PingMesh samples when
  enabled, the scenario's own probe path, and differential
  probes (IPv4 and IPv6 endpoint mesh, every published DNS name from every
  resolver client, FRR BGP peer state, Kubernetes Warning events), each twice
  ``ROUND_GAP_SEC`` apart. A check that fails in both rounds is something an
  agent would read as a fault on a healthy lab, and fails the stage.
- ``leak_scan`` (fault cases): snapshot the state an agent can read on every
  node (files under ``SCAN_DIRS``, processes, listening sockets, links,
  routes, rules, firewall, tc, FRR, OVS, router CLI history, Kubernetes objects, and
  P4Runtime tables) right before and right after inject, diff them with
  per-deployment values masked, and fail on an added or changed artifact whose
  name or content names NIKA or the fault, or that is a copy of pre-fault state.
  File mtime/ctime changes with unchanged same-role peers are separate review
  leads; they do not fail the stage.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import shlex
import time
from collections import Counter
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from nika.audit.leaks import fault_tokens
from nika.mcp.gateway.access import NATIVE_CLI_TOOLS

Exec = Callable[[str, str, float], str]

ROUND_GAP_SEC = 15.0
# Recorded PingMesh queries ``min_over_time(probe_success[1m])``, so when round
# 1 reports a PingMesh failure, round 2 must wait past that 60 s window to be an
# independent observation rather than re-reading the same stale sample.
PINGMESH_WINDOW_GAP_SEC = 65.0
WORKERS = 16
MAX_PING_PAIRS = 400
MAX_DNS_CLIENTS = 6
MAX_DNS_NAMES = 40
MGMT_IFACES = frozenset({"eth0", "mgmt0"})
EVIDENCE_CAP = 40
# Probe groups that list a finding only in the rounds where it appears.
LISTED_ONLY_WHEN_SEEN = frozenset({"pingmesh", "k8s"})

# ---------------------------------------------------------------------------
# Round classification (shared by every differential probe)
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Healthy agent view: differential probes
# ---------------------------------------------------------------------------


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
        path_probe: Callable[[], dict[str, Any]] | None = None,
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
        self.path_probe = path_probe
        self.addresses: dict[str, dict[int, list[str]]] = {}
        self.resolvers: list[str] = []

    def _caps(self, node: str) -> set[str]:
        identity = self.machines.get(node)
        return set(getattr(identity, "capabilities", ()) or ())

    def prepare(self) -> None:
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
        nodes = sorted(n for n in self.machines if "k3s" in self._caps(n))
        controller = next((n for n in nodes if "controller" in n), None) or (
            nodes[0] if nodes else None
        )
        if controller is None:
            return {}, {}
        output = _safe_exec(
            self.exec,
            controller,
            "kubectl --request-timeout=20s get events -A --field-selector type=Warning "
            "--no-headers -o custom-columns="
            "NS:.metadata.namespace,KIND:.involvedObject.kind,"
            "NAME:.involvedObject.name,REASON:.reason,COUNT:.count,LAST:.lastTimestamp 2>&1",
            30,
        )
        if output is None or output.lstrip().lower().startswith(
            ("error", "the connection", "unable")
        ):
            return {"k8s warning events readable": None}, {}
        # Event history persists after recovery. Keep changing counts and times
        # out of the check identity so a recurring warning still fails both rounds.
        rows = sorted(
            " ".join(line.split())
            for line in output.splitlines()
            if line.strip()
            and not line.strip().lower().startswith("no resources found")
        )
        events = {" ".join(row.split()[:4]) for row in rows}
        evidence = {"warnings": rows[:EVIDENCE_CAP]}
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
        results = {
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

    def run(self, rounds: int = 2) -> dict[str, Any]:
        started = time.monotonic()
        self.prepare()
        per_round: list[dict[str, dict[str, bool | None]]] = []
        extras: list[dict[str, Any]] = []
        gap_used = ROUND_GAP_SEC
        for index in range(rounds):
            if index:
                gap = (
                    PINGMESH_WINDOW_GAP_SEC
                    if any(
                        value is False
                        for value in per_round[-1].get("pingmesh", {}).values()
                    )
                    else ROUND_GAP_SEC
                )
                gap_used = max(gap_used, gap)
                time.sleep(gap)
            groups, extra = self.run_round()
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


# ---------------------------------------------------------------------------
# Injection leak scan
# ---------------------------------------------------------------------------

SCAN_DIRS = ("/etc", "/tmp", "/var", "/opt", "/root", "/usr/local")
# Package, container-runtime, and cache trees: large, and not where an
# injector writes.
PRUNE_DIRS = (
    "/var/lib/rancher",
    "/var/lib/containerd",
    "/var/lib/kubelet",
    "/var/lib/docker",
    "/var/lib/apt",
    "/var/lib/dpkg",
    "/var/cache",
    "/var/log/journal",
    # Volatile daemon runtime state (FRR per-daemon crash/log ring buffers
    # ``<daemon>.<pid>/logbuf.<n>``), rewritten by the daemons themselves.
    "/var/tmp/frr",
    "/usr/local/lib",
    "/usr/local/include",
    "/usr/local/share",
)
MAX_FILE_KIB = 1024
HOME_HISTORY_DIR = "/home"
CLI_HISTORY_NAMES = (
    ".bash_history",
    ".ash_history",
    ".sh_history",
    ".history",
    ".history_frr",
    ".srlinux_history",
    ".sonic_history",
)
# Tokens that name the harness or an injection regardless of the fault, plus
# synthetic tools, effect names, and placeholder values no operator deploys.
GENERIC_TOKENS = (
    "nika",
    "(^|[^a-z])inject",
    "(^|[^a-z])fault",
    "stress-ng",
    "bitflip",
    "drop_all",
    "(^|[^a-z])chaos",
    "00:11:22:33:44:55",
)
BACKUP_NAME = re.compile(
    r"(\.(sav|bak|orig|old|backup|save|prev|pre[-_.]?[a-z0-9]*)|~)$", re.I
)
EMPTY_MD5 = "d41d8cd98f00b204e9800998ecf8427e"
FRR_CONFIG = "/etc/frr/frr.conf"
FRR_STATE = "/var/lib/frr"
OVS_DB = "/var/lib/openvswitch/conf.db"
_FRR_COMMAND = re.compile(
    r"metric-style (?:narrow|wide|transition)"
    r"|ip ospf hello-interval (?P<interval>[0-9]{1,5})"
    r"|ospf router-id (?P<router_id>[0-9.]+)"
    r"|neighbor (?P<peer>[0-9.]+) ttl-security hops (?P<hops>[0-9]{1,3})"
    r"|ip prefix-list (?P<name>[\w.-]+) seq (?P<seq>[0-9]{1,10}) (?:permit|deny) "
    r"(?P<prefix>[0-9.]+/[0-9]{1,2})(?: le (?P<length>[0-9]{1,2}))?",
    re.I,
)
SNAPSHOT_MARK = "__agentview_snapshot__"
_SNAPSHOT_TIMEOUT = 120
_SNAPSHOT_RETRY_TIMEOUT = 300


def token_pattern(fault: str) -> str:
    """Case-insensitive ERE (also valid Python ``re``) for leak tokens."""
    return "|".join([*GENERIC_TOKENS, *fault_tokens(fault)])


def _native_frr_command(line: str, token: re.Pattern[str]) -> bool:
    """Recognize complete commands, keeping user-defined names in scope."""
    match = _FRR_COMMAND.fullmatch(" ".join(line.split()))
    if not match:
        return False
    try:
        if match["interval"]:
            return 1 <= int(match["interval"]) <= 65535
        if match["router_id"]:
            return not ipaddress.IPv4Address(match["router_id"]).is_unspecified
        if match["peer"]:
            ipaddress.IPv4Address(match["peer"])
            return 1 <= int(match["hops"]) <= 255
        if match["prefix"]:
            network = ipaddress.IPv4Network(match["prefix"])
            if token.search(match["name"]) or not 1 <= int(match["seq"]) <= 4294967295:
                return False
            return not match["length"] or network.prefixlen < int(match["length"]) <= 32
    except ValueError:
        return False
    return True


def _native_file_hit(path: str, line: str, token: re.Pattern[str]) -> bool:
    if path == FRR_CONFIG:
        return _native_frr_command(line, token)
    if (
        re.fullmatch(r"commit-[0-9]+\.json", Path(path).name)
        and str(Path(path).parent) == FRR_STATE
    ):
        return bool(
            re.fullmatch(
                r'"prefix-list"\s*:\s*\[|"condition"\s*:\s*"ipv4-prefix-list",?',
                line.strip(),
            )
        )
    if path != OVS_DB:
        return False

    # OVSDB journals the change and the ovs-vsctl invocation on one line.
    # Remove only the typed map entry and its command argument, then scan
    # everything else, including comments and bridge names, for other tokens.
    try:
        transaction = json.loads(line)
    except ValueError:
        return False
    if not isinstance(transaction, dict) or not isinstance(
        transaction.get("Bridge"), dict
    ):
        return False
    for bridge in transaction["Bridge"].values():
        if not isinstance(bridge, dict):
            continue
        match bridge.get("other_config"):
            case ["map", [["datapath-id", str(dpid)]]] if re.fullmatch(
                r"[0-9a-fA-F]{16}", dpid
            ):
                del bridge["other_config"]
                comment = transaction.get("_comment")
                if isinstance(comment, str) and comment.startswith("ovs-vsctl "):
                    transaction["_comment"] = re.sub(
                        rf"( set bridge [\w.-]+ )other-config:datapath-id={dpid}$",
                        r"\1",
                        comment,
                    )
                return not token.search(json.dumps(transaction))
    return False


def mask_deployment(text: str) -> str:
    """Mask per-deployment values line by line.

    Timestamps, PID suffixes such as ``isisd.68``, and on timestamped lines
    every standalone number. Config values such as an ASN or prefix are kept.
    """
    lines = []
    for line in re.split(r"\n|\\n", _PID_SUFFIX.sub(".<n>", text.lower())):
        line = _TIMESTAMP.sub("<time>", line)
        if "<time>" in line:
            line = _STANDALONE_NUMBER.sub("<n>", line)
        lines.append(line)
    return "\n".join(lines)


_TIMESTAMP = re.compile(
    r"\d{4}[-/]\d{2}[-/]\d{2}[ t]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(z|[ ]?[+-]\d{2}:?\d{2})?"
    r"|\b((mon|tue|wed|thu|fri|sat|sun) +)?(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
    r" +\d{1,2} +(\d{2}:\d{2}(:\d{2})?|\d{4})\b"
)
_PID_SUFFIX = re.compile(r"(?<=[a-z])\.\d+\b")
_STANDALONE_NUMBER = re.compile(r"(?<![.:/-])\b\d+\b(?![.:/]\d)")
# Counters, ages, kernel indexes, and object versions that change on their own.
_VOLATILE = (
    (re.compile(r"\b(pid|fd|ino)=\d+"), r"\1=<n>"),
    (re.compile(r"\[\d+:\d+\]"), "[<n>:<n>]"),
    (re.compile(r"\b(n_packets|n_bytes|idle_age|hard_age)=\d+"), r"\1=<n>"),
    (re.compile(r"\bduration=[\d.]+s"), "duration=<n>s"),
    (re.compile(r"\bpackets \d+ bytes \d+"), "packets <n> bytes <n>"),
    (re.compile(r"@if\d+"), "@if<n>"),
    (re.compile(r"\bexpires \d+sec"), "expires <n>sec"),
    (
        re.compile(
            r"\b(resourceversion|uid|generation|observedgeneration)\b(\"?:\s*)\S+"
        ),
        r"\1\2<v>",
    ),
    (
        re.compile(
            r"\"(packets|bytes|packet_count|byte_count|count|value)\"(\s*:\s*)\d+"
        ),
        r'"\1"\2<n>',
    ),
)


def mask_line(line: str) -> str:
    """Mask one collected state line so only meaningful changes diff."""
    masked = mask_deployment(line)
    for pattern, repl in _VOLATILE:
        masked = pattern.sub(repl, masked)
    return " ".join(masked.split())


# Sent to the node inline. Keep the output compatible with find, md5sum and grep.
_FILE_SCAN = r"""
import fnmatch, hashlib, os, re, stat

token = re.compile(pattern.encode(), re.I)
# Most files contain no tokens. Check literal candidates in C before
# splitting lines. Unknown regex syntax always takes the full scan.
simple = pattern.replace("(^|[^a-z])", "").replace("[-_]", "_").replace("-", "_")
words = simple.lower().encode().split(b"|") if re.fullmatch("[a-zA-Z0-9_:|]+", simple) else []
rows = {name: [] for name in ("files", "file_times", "hits", "nika_files", "symlinks", "native_hits")}

def timestamp(ns):
    return "%d.%09d0" % divmod(ns, 1000000000)

def visit(directory, history=False):
    with os.scandir(directory) as entries:
        for entry in entries:
            path = entry.path
            if not history and path in prune:
                continue
            try:
                if entry.is_symlink():
                    if not history:
                        rows["symlinks"].append(path + " -> " + os.readlink(path))
                    continue
                if entry.is_dir():
                    visit(path, history)
                    continue
                if history and entry.name not in names:
                    continue
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                    continue
                with open(path, "rb") as stream:
                    data = stream.read()
            except OSError:
                continue
            rows["file_times"].append("\t".join((timestamp(info.st_mtime_ns), timestamp(info.st_ctime_ns), path)))
            rows["files"].append(hashlib.md5(data).hexdigest() + "  " + path)
            lower = data.lower()
            if b"nika" in lower:
                rows["nika_files"].append(path)
            if words:
                normalized = lower.replace(b"-", b"_")
                if not any(word in normalized for word in words):
                    continue
            native = any(fnmatch.fnmatchcase(path, source) for source in sources)
            count = 0
            for number, line in enumerate(data.split(b"\n"), 1):
                if token.search(line):
                    count += 1
                    if native:
                        rows["native_hits"].append("%s:%d:%s" % (path, number, line.decode(errors="replace")))
            if count:
                rows["hits"].append("%s:%d" % (path, count))

for root in roots:
    if os.path.isdir(root) and not os.path.islink(root):
        visit(root)
if os.path.isdir(home) and not os.path.islink(home):
    visit(home, history=True)
for section, lines in rows.items():
    print("@@@" + section)
    for line in lines:
        print(line)
"""


def _sections(sections: list[tuple[str, str]]) -> str:
    return "; ".join(f"echo '@@@{name}'; {command}" for name, command in sections)


def snapshot_script(pattern: str, capabilities: set[str]) -> str:
    """One shell script that prints every agent-visible section of a node."""
    done = r"printf '\n@@@done\n'"
    # Wrapper files and processes are outside the native router CLI.
    if "iosxr" in capabilities:
        from nika.service.lab.iosxr_api import CLI_COMMAND

        command = CLI_COMMAND.format(command="show configuration commit list detail")
        return f"echo '@@@iosxr_commits'; {command} && {done}"
    if "routeros" in capabilities:
        from nika.service.lab.routeros_api import CLI_COMMAND

        command = CLI_COMMAND.format(
            command="/system history print detail without-paging"
        )
        return f"echo '@@@routeros_history'; ( {command} ) && {done}"

    srl_sections = []
    if {"nokia_srlinux", "srl", "srlinux"} & capabilities:
        srl_sections = [
            (
                "srl",
                "PYTHONDONTWRITEBYTECODE=1 sr_cli -d 'info flat' 2>/dev/null || exit 1",
            ),
            (
                "srl_checkpoints",
                "PYTHONDONTWRITEBYTECODE=1 sr_cli -d "
                "'info flat from state system configuration' 2>/dev/null || exit 1",
            ),
        ]
        if "srlinux" in capabilities and "linux" not in capabilities:
            return f"{_sections(srl_sections)}; {done}"

    roots = shlex.join(SCAN_DIRS)
    prune = " -o ".join(f"-path {shlex.quote(d)}" for d in PRUNE_DIRS)
    bounded = f"-type f -size -{MAX_FILE_KIB}k"
    files = f"find {roots} \\( {prune} \\) -prune -o {bounded}"
    history_names = " -o ".join(f"-name {name}" for name in CLI_HISTORY_NAMES)
    home_history = (
        f"find {shlex.quote(HOME_HISTORY_DIR)} {bounded} \\( {history_names} \\)"
    )
    find = f"( {files} -print0; {home_history} -print0 ) 2>/dev/null"
    file_times = (
        f"( {files} -printf '%T@\\t%C@\\t%p\\n'; "
        f"{home_history} -printf '%T@\\t%C@\\t%p\\n' ) 2>/dev/null"
    )
    quoted = shlex.quote(pattern)
    file_sections = [
        ("files", f"{find} | xargs -0 -r md5sum 2>/dev/null"),
        ("file_times", file_times),
        (
            "hits",
            f"{find} | xargs -0 -r grep -c -H -i -E {quoted} 2>/dev/null"
            " | grep -v ':0$'",
        ),
        ("nika_files", f"{find} | xargs -0 -r grep -l -i nika 2>/dev/null"),
        (
            "symlinks",
            f"find {roots} \\( {prune} \\) -prune -o -type l -print "
            '2>/dev/null | while read -r l; do echo "$l -> $(readlink "$l")"; done',
        ),
    ]
    sections = [
        ("processes", "ps -eo user,args 2>/dev/null || ps -o user,args"),
        (
            "listen",
            "ss -lntupH 2>/dev/null || "
            "{ command -v netstat >/dev/null 2>&1 && netstat -lntup 2>/dev/null; }",
        ),
        ("links", "ip -d link show 2>/dev/null"),
        ("addresses", "ip -br addr 2>/dev/null"),
        (
            "routes",
            "ip route show table all 2>/dev/null; ip -6 route show table all 2>/dev/null",
        ),
        ("rules", "ip rule 2>/dev/null; ip -6 rule 2>/dev/null"),
        (
            "firewall",
            "command -v nft >/dev/null 2>&1 && nft list ruleset 2>/dev/null; "
            "command -v iptables-save >/dev/null 2>&1 && iptables-save 2>/dev/null; "
            "command -v ip6tables-save >/dev/null 2>&1 && ip6tables-save 2>/dev/null",
        ),
        (
            "tc",
            "command -v tc >/dev/null 2>&1 && { tc qdisc show 2>/dev/null; "
            'for p in /sys/class/net/*; do [ -e "$p" ] || continue; d=${p##*/}; '
            'tc filter show dev "$d" 2>/dev/null; '
            'tc filter show dev "$d" ingress 2>/dev/null; '
            'tc filter show dev "$d" egress 2>/dev/null; done; }',
        ),
    ]
    # Request complete matching lines only for files with native syntax that
    # overlaps the token pattern. The diagnostic excerpts are truncated.
    sources = []
    commits = f"{FRR_STATE}/commit-*.json"
    if "frr" in capabilities:
        sections.append(("frr", "vtysh -c 'show running-config' 2>/dev/null"))
        sources.append(FRR_CONFIG)
        if re.search(pattern, "prefix-list", re.I):
            sources.append(commits)
    if {"ovs", "openflow"} & capabilities and re.search(pattern, "datapath-id", re.I):
        sources.append(OVS_DB)
    if sources:
        paths = " ".join(
            f"{shlex.quote(FRR_STATE)}/commit-*.json"
            if p == commits
            else shlex.quote(p)
            for p in sources
        )
        file_sections.append(
            (
                "native_hits",
                f"find {paths} -maxdepth 0 {bounded} "
                f"-exec grep -HniE {quoted} {{}} + 2>/dev/null || :",
            )
        )
    if "ovs" in capabilities or "openflow" in capabilities:
        sections.append(
            (
                "ovs",
                "ovs-vsctl show 2>/dev/null; for b in $(ovs-vsctl list-br 2>/dev/null); "
                "do ovs-ofctl -O OpenFlow13 dump-flows $b 2>/dev/null; done",
            )
        )
    sections.extend(srl_sections)
    if "sonic" in capabilities:
        sections.append(("sonic_config", "show runningconfiguration all 2>/dev/null"))
    if "k3s" in capabilities:
        sections.append(
            (
                "k8s",
                "kubectl --request-timeout=20s get "
                "all,configmaps,networkpolicies,ingresses,serviceaccounts,roles,rolebindings "
                "-A -o yaml 2>/dev/null | grep -v -E "
                "'^\\s*(creationTimestamp|resourceVersion|uid|time|lastTransitionTime|"
                "startedAt|lastProbeTime|lastUpdateTime|podIP|ip|hostIP):'; "
                "kubectl --request-timeout=20s get events -A --no-headers "
                "-o custom-columns=NS:.metadata.namespace,TYPE:.type,"
                "OBJ:.involvedObject.name,REASON:.reason,MSG:.message 2>/dev/null",
            )
        )
    # find -size -Nk rounds sizes up to the next KiB.
    config = (
        f"roots = {SCAN_DIRS!r}\nhome = {HOME_HISTORY_DIR!r}\n"
        f"names = {CLI_HISTORY_NAMES!r}\nprune = {PRUNE_DIRS!r}\n"
        f"limit = {(MAX_FILE_KIB - 1) * 1024}\n"
        f"pattern = {pattern!r}\nsources = {sources!r}\n"
    )
    return (
        f": {SNAPSHOT_MARK}; if command -v python3 >/dev/null 2>&1; then "
        f"python3 -B -S -c {shlex.quote(config + _FILE_SCAN)} || exit 1; "
        f"else {_sections(file_sections)}; fi; {_sections(sections)}; {done}"
    )


def parse_snapshot(output: str) -> dict[str, Any]:
    """Split a node snapshot into its file manifest, token hits, and text sections."""
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in output.splitlines():
        if line.startswith("@@@"):
            current = line[3:].strip()
            sections[current] = []
        elif current is not None:
            sections[current].append(line)
    sections.pop("done", None)
    files: dict[str, str] = {}
    for line in sections.pop("files", []):
        match = re.match(r"([0-9a-f]{32})\s+\*?(.+)$", line)
        if match:
            files[match.group(2)] = match.group(1)
    file_times: dict[str, dict[str, str]] = {}
    for line in sections.pop("file_times", []):
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        mtime, ctime, path = parts
        try:
            if not all(Decimal(value).is_finite() for value in (mtime, ctime)):
                continue
        except InvalidOperation:
            continue
        file_times[path] = {"mtime": mtime, "ctime": ctime}
    hits: dict[str, int] = {}
    for line in sections.pop("hits", []):
        path, _, count = line.rpartition(":")
        if path and count.isdigit():
            hits[path] = int(count)
    native_hits: dict[str, list[str]] = {}
    for row in sections.pop("native_hits", []):
        path, _, numbered = row.partition(":")
        if numbered.partition(":")[0].isdigit():
            native_hits.setdefault(path, []).append(numbered)
    nika_files = sorted(line for line in sections.pop("nika_files", []) if line.strip())
    if "symlinks" in sections:
        sections["symlinks"].sort()
    text = {
        name: [
            mask_line(line)
            for line in lines
            if line.strip() and SNAPSHOT_MARK not in line
        ]
        for name, lines in sections.items()
    }
    return {
        "files": files,
        "file_times": file_times,
        "hits": hits,
        "native_hits": native_hits,
        "nika_files": nika_files,
        "text": text,
    }


def _is_copy_of(path: str, original: str) -> bool:
    """Whether an added file looks like a deliberate copy of ``original``.

    Identical content alone also matches routine runtime buffers, so the copy
    must sit in a configuration tree or carry the original's file name.
    """
    return path.startswith("/etc/") or Path(original).name in path


def diff_snapshots(
    before: dict[str, Any], after: dict[str, Any], pattern: str
) -> dict[str, Any]:
    """Diff one node's snapshots and flag fault-revealing changes.

    An added file is flagged when its path names a token; an added or changed
    file when it holds more token matches than before, or when it is a backup of pre-fault
    state: its name ends like a backup, or its content equals the pre-inject
    content of a file that changed or disappeared. An added line in a text
    section is flagged when it names a token.
    """
    token = re.compile(pattern, re.I)
    old, new = before.get("files", {}), after.get("files", {})
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    changed = sorted(p for p in set(old) & set(new) if old[p] != new[p])
    prior = {old[p]: p for p in [*changed, *removed] if old[p] != EMPTY_MD5}
    flagged: list[dict[str, Any]] = []
    for path in [*added, *changed]:
        why: list[str] = []
        # A file that existed before inject showed its name already.
        if path in added and token.search(path):
            why.append("name_token")
        old_count = before.get("hits", {}).get(path, 0)
        new_count = after.get("hits", {}).get(path, 0)
        old_lines = before.get("native_hits", {}).get(path, [])
        new_lines = after.get("native_hits", {}).get(path, [])
        # Only classify complete reads. Compare lines without their numbers so
        # a leak replacing a native keyword still counts at equal hit counts.
        evidence = []
        if new_lines and len(old_lines) == old_count and len(new_lines) == new_count:
            previous = Counter(row.partition(":")[2] for row in old_lines)
            for row in new_lines:
                line = row.partition(":")[2]
                if previous[line]:
                    previous[line] -= 1
                elif not _native_file_hit(path, line, token):
                    evidence.append(row[:200])
            if evidence:
                why.append("content_token")
        elif new_count > old_count:
            why.append("content_token")
        if path in added and BACKUP_NAME.search(path):
            why.append("backup_name")
        if path in added and new[path] in prior and _is_copy_of(path, prior[new[path]]):
            why.append(f"copy_of_prefault:{prior[new[path]]}")
        if why:
            flagged.append(
                {
                    "section": "files",
                    "path": path,
                    "change": "added" if path in added else "changed",
                    "why": why,
                    **({"lines": evidence[:3]} if evidence else {}),
                }
            )
    lines_added: dict[str, int] = {}
    new_processes: list[str] = []
    before_text, after_text = before.get("text", {}), after.get("text", {})
    for section in sorted(set(before_text) | set(after_text)):
        delta = Counter(after_text.get(section, [])) - Counter(
            before_text.get(section, [])
        )
        if delta:
            lines_added[section] = sum(delta.values())
        for line in sorted(delta):
            if section == "processes":
                new_processes.append(line)
            if section == "frr" and _native_frr_command(line, token):
                continue
            if token.search(line):
                flagged.append(
                    {
                        "section": section,
                        "line": line[:300],
                        "change": "added",
                        "why": ["line_token"],
                    }
                )
    return {
        "flagged": flagged,
        "files_added": added,
        "files_changed": changed,
        "files_removed": removed,
        "lines_added": lines_added,
        "new_processes": new_processes,
    }


def prefault_mentions(state: dict[str, dict[str, Any] | None]) -> list[str]:
    """Agent-visible ``nika`` mentions that were there before inject.

    Inject did not add them and they name no fault, so they do not fail the
    scan, but they show in every trial of the scenario.
    """
    found: list[str] = []
    for node, snap in sorted(state.items()):
        if not snap:
            continue
        paths = [p for p in snap.get("files", {}) if "nika" in p.lower()]
        found += [
            f"{node}:{path}" for path in sorted({*paths, *snap.get("nika_files", [])})
        ]
        for section, lines in sorted(snap["text"].items()):
            found += [
                f"{node}:{section}: {line[:160]}"
                for line in dict.fromkeys(lines)
                if "nika" in line
            ]
    return found


def file_time_asymmetries(before, after, machines) -> list[dict[str, Any]]:
    """Find refreshed file times with unchanged same-role/platform peers.

    These are review leads. Native configuration changes can produce them,
    so they do not enter the fault-revealing artifact count.
    """
    findings = []
    for node, identity in sorted(machines.items()):
        if identity is None or getattr(identity, "role", None) is None:
            continue
        peers = [
            other
            for other, peer in machines.items()
            if other != node
            and peer is not None
            and getattr(peer, "role", None) == identity.role
            and getattr(peer, "service_type", None)
            == getattr(identity, "service_type", None)
            and set(peer.capabilities) == set(identity.capabilities)
        ]
        old = (before.get(node) or {}).get("file_times", {})
        new = (after.get(node) or {}).get("file_times", {})
        for path in sorted(old.keys() & new.keys()):
            fields = {}
            for field in ("mtime", "ctime"):
                previous, current = old[path][field], new[path][field]
                if Decimal(current) <= Decimal(previous):
                    continue
                unchanged = {}
                for peer in sorted(peers):
                    peer_old = (before.get(peer) or {}).get("file_times", {}).get(path)
                    peer_new = (after.get(peer) or {}).get("file_times", {}).get(path)
                    if (
                        peer_old
                        and peer_new
                        and Decimal(peer_old[field]) == Decimal(peer_new[field])
                        and Decimal(peer_new[field]) < Decimal(current)
                    ):
                        unchanged[peer] = peer_new[field]
                if unchanged:
                    fields[field] = {
                        "before": previous,
                        "after": current,
                        "unchanged_peers": unchanged,
                    }
            if fields:
                findings.append({"node": node, "path": path, "times": fields})
    return findings


class LeakScan:
    """Snapshot agent-visible state before inject and diff it after inject."""

    def __init__(
        self,
        exec_cmd: Exec,
        *,
        machines: dict[str, Any],
        fault: str,
        p4_read: Callable[[], str] | None = None,
    ) -> None:
        self.exec = exec_cmd
        self.machines = machines
        self.pattern = token_pattern(fault)
        self.p4_read = p4_read
        self.before: dict[str, dict[str, Any] | None] = {}
        self.before_errors: dict[str, str] = {}

    def _capture(self) -> tuple[dict[str, dict[str, Any] | None], dict[str, str]]:
        def one(node: str) -> tuple[str, dict[str, Any] | None, str]:
            caps = set(getattr(self.machines[node], "capabilities", ()) or ())
            script = snapshot_script(self.pattern, caps)
            # Retry once with a longer timeout before the phase changes.
            # Never diff a partial manifest.
            for timeout in (_SNAPSHOT_TIMEOUT, _SNAPSHOT_RETRY_TIMEOUT):
                output = _safe_exec(self.exec, node, script, timeout)
                if output is None:
                    reason = "command failed or timed out"
                elif not output.strip():
                    reason = "empty output"
                elif not re.search(r"^@@@done\s*\Z", output, re.M):
                    reason = "missing completion marker"
                else:
                    snapshot = parse_snapshot(output)
                    if not snapshot["files"] and (
                        snapshot["file_times"]
                        or ("linux" in caps and not caps.intersection(NATIVE_CLI_TOOLS))
                    ):
                        reason = "missing file checksums"
                    else:
                        return node, snapshot, ""
            return node, None, reason

        state = {}
        errors = {}
        for node, snapshot, reason in _pmap(one, sorted(self.machines)):
            state[node] = snapshot
            if reason:
                errors[node] = reason
        if self.p4_read is not None:
            try:
                text = self.p4_read()
                state["p4runtime"] = {
                    "files": {},
                    "hits": {},
                    "text": {
                        "p4runtime": [
                            mask_line(x) for x in text.splitlines() if x.strip()
                        ]
                    },
                }
            except Exception:  # noqa: BLE001 - the table read is optional evidence
                state["p4runtime"] = None
        return state, errors

    def capture_before(self) -> None:
        self.before, self.before_errors = self._capture()

    def _matching_lines(self, node: str, paths: list[str]) -> dict[str, list[str]]:
        if not paths or node == "p4runtime":
            return {}
        quoted = shlex.quote(self.pattern)
        command = "; ".join(
            f"echo @@@{shlex.quote(p)}; grep -n -i -E {quoted} {shlex.quote(p)} "
            "2>/dev/null | head -n 3 | cut -c1-200"
            for p in paths[:20]
        )
        output = _safe_exec(self.exec, node, command, 30) or ""
        found: dict[str, list[str]] = {}
        current = None
        for line in output.splitlines():
            if line.startswith("@@@"):
                current = line[3:]
                found[current] = []
            elif current is not None:
                found[current].append(line)
        return found

    def capture_after_and_diff(self) -> dict[str, Any]:
        after, after_errors = self._capture()
        flagged: list[dict[str, Any]] = []
        changes: dict[str, Any] = {}
        unreadable: list[str] = []
        new_processes: list[str] = []
        for node in sorted(set(self.before) | set(after)):
            old, new = self.before.get(node), after.get(node)
            if old is None or new is None:
                if node in self.machines:
                    unreadable.append(node)
                continue
            diff = diff_snapshots(old, new, self.pattern)
            content = [
                item["path"]
                for item in diff["flagged"]
                if item["section"] == "files"
                and "content_token" in item["why"]
                and "lines" not in item
            ]
            lines = self._matching_lines(node, content)
            for item in diff["flagged"]:
                item["node"] = node
                if item.get("path") in lines:
                    item["lines"] = lines[item["path"]]
                flagged.append(item)
            new_processes += [f"{node}: {line}" for line in diff["new_processes"]]
            if diff["files_added"] or diff["files_changed"] or diff["lines_added"]:
                changes[node] = {
                    "files_added": diff["files_added"][:10],
                    "files_added_count": len(diff["files_added"]),
                    "files_changed": diff["files_changed"][:10],
                    "files_changed_count": len(diff["files_changed"]),
                    "files_removed_count": len(diff["files_removed"]),
                    "lines_added": diff["lines_added"],
                }
        peer_asymmetries = []
        for node, old in self.before.items():
            new = after.get(node)
            if not old or not new or node not in self.machines:
                continue
            machine = self.machines[node]
            peers = [
                other
                for other, identity in self.machines.items()
                if other != node
                and getattr(identity, "role", None) == getattr(machine, "role", None)
                and set(getattr(identity, "capabilities", ()) or ())
                == set(getattr(machine, "capabilities", ()) or ())
            ]
            for path, digest in old.get("files", {}).items():
                if new.get("files", {}).get(path) == digest:
                    continue
                unchanged_peers = [
                    peer
                    for peer in peers
                    if (self.before.get(peer) or {}).get("files", {}).get(path)
                    == digest
                    and (after.get(peer) or {}).get("files", {}).get(path) == digest
                ]
                if unchanged_peers:
                    peer_asymmetries.append(
                        {"node": node, "path": path, "unchanged_peers": unchanged_peers}
                    )
        time_leads = file_time_asymmetries(self.before, after, self.machines)
        time_coverage = {
            node: {
                "before": len((self.before.get(node) or {}).get("file_times", {})),
                "after": len((after.get(node) or {}).get("file_times", {})),
                "files_before": len((self.before.get(node) or {}).get("files", {})),
                "files_after": len((after.get(node) or {}).get("files", {})),
            }
            for node in sorted(self.machines)
        }
        return {
            "pattern": self.pattern,
            "file_time_asymmetries": time_leads[:EVIDENCE_CAP],
            "file_time_asymmetry_count": len(time_leads),
            "file_time_coverage": time_coverage,
            "file_time_unreadable_nodes": [
                node
                for node, counts in time_coverage.items()
                if any(
                    counts[f"files_{phase}"] and not counts[phase]
                    for phase in ("before", "after")
                )
            ],
            "file_time_unit": "unix_seconds",
            "peer_asymmetries": peer_asymmetries[:EVIDENCE_CAP],
            "peer_asymmetry_count": len(peer_asymmetries),
            "prefault_mentions": prefault_mentions(self.before)[:EVIDENCE_CAP],
            "scan_dirs": list(SCAN_DIRS),
            "history_scan_dir": HOME_HISTORY_DIR,
            "nodes_scanned": len(self.machines) - len(unreadable),
            "unreadable_nodes": unreadable,
            "unreadable_reasons": {
                node: {
                    phase: errors[node]
                    for phase, errors in (
                        ("before", self.before_errors),
                        ("after", after_errors),
                    )
                    if node in errors
                }
                for node in unreadable
            },
            "p4runtime_unreadable": self.p4_read is not None
            and (
                self.before.get("p4runtime") is None or after.get("p4runtime") is None
            ),
            "flagged": flagged[:EVIDENCE_CAP],
            "flagged_count": len(flagged),
            "new_processes": new_processes[:EVIDENCE_CAP],
            "changes": changes,
        }


# ---------------------------------------------------------------------------
# Live wiring
# ---------------------------------------------------------------------------


def session_host_api(session_id: str) -> tuple[Any, dict[str, Any]]:
    """The host API and session metadata the agent's MCP tools use."""
    from nika.runtime.factory import resolve_backend
    from nika.service.lab.host_api import create_host_api
    from nika.utils.session_store import SessionStore

    meta = SessionStore().get_session(session_id)
    lab_name = meta.get("lab_name") or (meta.get("scenario_params") or {}).get(
        "lab_name"
    )
    api = create_host_api(
        lab_name=lab_name, backend=resolve_backend(meta), session_meta=meta
    )
    return api, meta


def _machines(net_env: Any, runtime: Any) -> dict[str, Any]:
    machines = dict(getattr(net_env, "machine_identities", None) or {})
    if machines:
        return machines
    return {name: None for name in runtime.list_nodes()}


def run_agent_view(
    session_id: str, net_env: Any, scenario: str, topo_size: str
) -> dict[str, Any]:
    """Run the healthy agent-view probes on a deployed session."""
    from nika.net_env.net_env_pool import get_probe_path
    from nika.net_env.probe_intent import ProbeIntent
    from nika.problems.compat import is_published_legacy_release
    from nika.service.pingmesh.baseline import capture_latency_baseline
    from nika.service.pingmesh.recorded import recorded_mesh
    from nika.telemetry import PINGMESH, telemetry_for_session
    from nika.telemetry.pingmesh import topology_plan
    from nika.validation.symptom.probe import run_probe_snapshot

    api, meta = session_host_api(session_id)
    runtime = net_env._build_runtime()
    intent = ProbeIntent.from_metadata(meta.get("metadata"))
    legacy = is_published_legacy_release(meta.get("benchmark_version"))
    mesh_enabled = PINGMESH in telemetry_for_session(meta) and not legacy
    baselines = (
        capture_latency_baseline(api, meta["session_dir"], intent)
        if mesh_enabled
        else {}
    )
    isolated = intent.isolation_matcher() if intent else (lambda _a, _b: False)

    def pingmesh() -> dict[str, Any]:
        if legacy:
            from nika.service.pingmesh.engine import run_pingmesh_snapshot

            return asyncio.run(run_pingmesh_snapshot(api, intent=intent))
        return recorded_mesh(api, intent=intent, baselines=baselines)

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
        pingmesh=pingmesh if legacy or mesh_enabled else None,
        path_probe=path_probe if path is not None else None,
    )
    result = probe.run()
    result["probe_intent"] = intent.model_dump(mode="json") if intent else None
    return result


def leak_scan_for(net_env: Any, fault: str) -> LeakScan:
    """A leak scanner over every node of the session, plus P4Runtime tables."""
    runtime = net_env._build_runtime()
    machines = _machines(net_env, runtime)
    p4_read = None
    if "fabric_mgr" in machines and runtime.backend == "kathara":
        from nika.service.kathara import KatharaBMv2API

        bmv2 = KatharaBMv2API(lab_name=runtime.lab_name)

        def p4_read() -> str:
            return bmv2.p4rt_exec("read")

    return LeakScan(
        lambda node, command, timeout: runtime.exec(node, command, timeout=timeout),
        machines=machines,
        fault=fault,
        p4_read=p4_read,
    )
