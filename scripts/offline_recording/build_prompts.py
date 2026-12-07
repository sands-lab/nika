"""Build prompts of about 30k tokens from an exported dataset.

Each prompt is built from one recorded task: the network description, a
balanced sample of the recorded evidence, network-wide test summaries, the
fault types, and the answer format.

* Evidence: the views that hold the reference diagnosis of the injected fault
  (the oracle playbook's evidence steps, mapped to recorded views by command
  family) are always included.
* Mirrors: the same views are shown for up to two peer devices of the same
  role, so a view's presence never singles out the faulty device.
* Distractors: other devices and other views are sampled at random from the
  whole recording.
* Balance: every device in a prompt shows the same number of views, and every
  view is capped at the same size. Healthy tasks get groups of mirrored views
  with the same shape, chosen at random.

    uv run --with tiktoken python scripts/offline_recording/build_prompts.py \
        results/dataset --samples 10

Writes into the dataset folder: ``prompts_30k.jsonl`` with every sample, and
for each task ``incidents/<fault_type>/<task_id>/prompts_30k/`` with the
readable samples and their build checks.
"""

from __future__ import annotations

import argparse
import collections
import csv
import hashlib
import json
import random
import re
import shutil
import statistics
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from prompt_text import (  # noqa: E402
    Pseudonyms,
    cap,
    collapse_duplicates,
    compact_json,
    normalize,
)

MAX_TOKENS = 30_000
BUDGET_NAME = "30k"  # names the output files: prompts_30k.jsonl, prompts_30k/
TARGET_TOKENS = 28_500  # leaves room for tokenizer differences
DEVICES_PER_PROMPT = 10
VIEWS_PER_DEVICE = 3
MIRRORS = 2
START_VIEW_CHARS = 6_000
MIN_VIEW_CHARS = 1_200
TELEMETRY_ROWS = 40
FLOW_ROWS = 15
ENCODING = "cl100k_base"
DEVICE_TEXT_PERCENTILE = 30
MIN_FILL_CHARS = 300
MIN_VIEW_TEXT = 60  # shorter views are empty or near-empty and never sampled
GROUP_DEVICE_SHARE = 0.75  # at most this share of a prompt's devices are in groups
# Group views (evidence, its mirrors, healthy look-alikes) keep at least this.
MIN_GROUP_CHARS = 2_500
TIE_TOLERANCE = 0.05  # sizes within 5% of the largest count as tied in QA

# Oracle command families -> recorded device views. Order does not matter; a
# command that chains several reads maps to all matching views.
COMMAND_VIEWS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\bvtysh\b.*running-config", re.S), "frr_config"),
    (re.compile(r"\bvtysh\b.*\bbgp\b", re.S), "frr_bgp"),
    (re.compile(r"\bvtysh\b.*\b(ospf|isis)\b", re.S), "frr_igp"),
    (re.compile(r"\bvtysh\b.*show ip route", re.S), "frr_rib"),
    (re.compile(r"\bnft\b|\biptables"), "firewall"),
    (re.compile(r"\bip\b[^|;]*\broute\b|blackhole"), "routes"),
    (re.compile(r"\bip\b[^|;]*\bneigh|\barping\b|/proc/net/arp"), "neighbors"),
    (re.compile(r"\bip\b[^|;]*\b(addr|link)\b|/sys/class/net"), "interfaces"),
    (re.compile(r"\bwg\b"), "wireguard"),
    (re.compile(r"resolv\.conf|dhclient"), "resolver"),
    (
        re.compile(
            r"dhcpd|/etc/dhcp|\.leases|/etc/bind|/etc/lb-agent|/var/lib/lb-agent"
        ),
        "app_config",
    ),
    (re.compile(r"\b(ps|pgrep)\b"), "processes"),
    (re.compile(r"\bss\b|\bnetstat\b"), "sockets"),
    (re.compile(r"\bconntrack\b"), "conntrack"),
    (re.compile(r"\bsysctl\b"), "sysctl"),
    (re.compile(r"/proc/net/snmp|\bnstat\b"), "netstat_counters"),
    (re.compile(r"cgroup|cpu\.max|\buptime\b"), "system"),
    (re.compile(r"\btc\b"), "tc"),
    (re.compile(r"ovs-ofctl|ovs-vsctl"), "ovs"),
    (re.compile(r"kubectl[^|;]*\bevents?\b"), "k8s_events"),
    (re.compile(r"kubectl[^|;]*\blogs\b"), "k8s_pod_logs"),
    (re.compile(r"kubectl"), "k8s_objects"),
    (re.compile(r"openssl|ssl_verify|curl -v"), "tls_certificates"),
    (re.compile(r"/var/log/|/tmp/[\w.-]+\.log"), "logs"),
    (re.compile(r"\bbridge (fdb|link)\b"), "bridge"),
]
# Tools that read controller state rather than a device shell.
TOOL_VIEWS = {
    "p4rt_exec": ("p4runtime", "p4runtime_read"),
    "sdn_onos_rest": ("onos", "onos_rest"),
}
CONTROLLER_FILES = {
    "p4runtime_read.json": ("p4runtime", "p4runtime_read"),
    "p4runtime_counters.json": ("p4runtime", "p4runtime_counters"),
    "onos_rest.json": ("onos", "onos_rest"),
    "onos_karaf.log": ("onos", "onos_log"),
}

HEADER = (
    "You are a network troubleshooting expert. An alert was raised in the network below at time "
    "t=0. Decide whether the network actually has a fault and, if so, localize the faulty "
    "component and identify the root cause.\n\n## Network\n{description}\n\n"
    "## Evidence\nThe network was observed from about 2 minutes before to about 4 minutes after "
    "the alert; times are relative to the alert. A fault, if there is one, can start shortly "
    "before the alert. The network tests below cover the whole period. Device views show the "
    "state of a sample of devices at the end of the period, plus summaries of their counters, "
    "logs and flows. Every device shows the same number of views. Most views are unrelated to "
    "any fault, and the network may have no fault at all.\n"
)
FOOTER = (
    '\n## Fault types\n{faults}\n\n## Answer\nReturn JSON: {{"is_anomaly": true|false, '
    '"root_causes": [{{"resource_id": "...", "fault_type": "..."}}]}}. resource_id is '
    "node/<name>, interface/<node>/<interface>, link/<node>:<interface>--<node>:<interface>, or "
    "k8s/<Kind>/<namespace>/<name>. For a network without a fault, return is_anomaly false and an "
    "empty root_causes list.\n"
)


# --------------------------------------------------------------------- inputs
def _ts(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


class Task:
    def __init__(self, root: Path, task_id: str, path: str) -> None:
        self.id = task_id
        self.path = path
        self.dir = root / path / "full"
        self.info = json.loads((self.dir / "task.json").read_text())
        self.label = json.loads((root / path / "answer.json").read_text())
        tl = json.loads((self.dir / "timeline.json").read_text())
        self.start, self.alert, self.end = (
            _ts(tl["recording_start"]),
            _ts(tl["alert_time"]),
            _ts(tl["recording_end"]),
        )
        self.window = (self.start - 3600, self.end + 3600)
        self.devices = {d["name"]: d for d in self.info["devices"]}
        self.views: dict[str, dict[str, Path]] = collections.defaultdict(dict)
        for dev in sorted(self.devices):
            for f in sorted((self.dir / "devices" / dev).glob("*.txt")):
                self.views[dev][f.stem] = f
        self.cap_devices: dict[str, str] = {}
        for cap_name in ("p4runtime", "onos"):
            for name, d in self.devices.items():
                if cap_name in d["capabilities"] and d["role"] == "controller":
                    self.cap_devices[cap_name] = name
        for fname, (cap_name, view) in CONTROLLER_FILES.items():
            f = self.dir / "controllers" / fname
            if f.exists() and cap_name in self.cap_devices:
                self.views[self.cap_devices[cap_name]][view] = f
        self._prom = None

    # -- answer ----------------------------------------------------------------
    @property
    def faulty_devices(self) -> set[str]:
        out = set()
        for c in self.label["root_causes"]:
            kind, _, rest = c["resource_id"].partition("/")
            if kind == "node":
                out.add(rest)
            elif kind == "interface":
                out.add(rest.split("/")[0])
            elif kind == "link":
                out.update(e.split(":")[0] for e in rest.split("--"))
        return out

    def evidence(self) -> list[tuple[str, str]]:
        """(device, view) pairs that hold the oracle's evidence."""
        from nika.agents.oracle.plan import fault_plan

        pairs: list[tuple[str, str]] = []
        for inp in self.label.get("oracle_input") or []:
            plan = fault_plan(
                inp["problem"], inp["scenario"], inp["scenario_params"], inp["inject"]
            )
            outputs: dict[str, str] = collections.defaultdict(str)
            for step in plan.playbook.steps:
                if not step.evidence:
                    continue
                try:
                    args = dict(
                        step.args(outputs) if callable(step.args) else step.args
                    )
                except Exception:  # noqa: BLE001 - arguments built from live outputs
                    continue
                if step.tool in TOOL_VIEWS:
                    cap_name, view = TOOL_VIEWS[step.tool]
                    dev = self.cap_devices.get(cap_name)
                    if dev and view in self.views[dev]:
                        pairs.append((dev, view))
                    continue
                dev, command = args.get("host_name"), str(args.get("command", ""))
                if step.tool != "exec_shell" or dev not in self.views:
                    continue
                for pattern, view in COMMAND_VIEWS:
                    if pattern.search(command) and view in self.views[dev]:
                        pairs.append((dev, view))
        # The faulty components' own devices show the same kinds of views.
        names = {v for _, v in pairs}
        for dev in sorted(self.faulty_devices):
            pairs += [(dev, v) for v in sorted(names) if v in self.views.get(dev, {})]
        # A chained command can map to many views; keep the most specific ones
        # (tool views first, then COMMAND_VIEWS order) so every device shows
        # the same number of views as in tasks without a fault.
        rank = {view: i for i, (_, view) in enumerate(COMMAND_VIEWS)}
        by_dev: dict[str, list[str]] = collections.defaultdict(list)
        for dev, view in dict.fromkeys(pairs):
            by_dev[dev].append(view)
        return [
            (dev, view)
            for dev, views in by_dev.items()
            for view in sorted(views, key=lambda v: rank.get(v, -1))[:VIEWS_PER_DEVICE]
        ]

    # -- derived views ---------------------------------------------------------
    def rel(self, ts: float) -> str:
        return f"t{ts - self.alert:+.0f}s"

    def prometheus(self) -> dict[str, list[tuple[str, str, float, float, bool]]]:
        """Per device: (metric, series, before, after, is_counter) with change."""
        if self._prom is not None:
            return self._prom
        rows: dict[str, list] = collections.defaultdict(list)
        for f in sorted((self.dir / "telemetry" / "prometheus").glob("*.csv")):
            metric = f.stem
            counter = metric.endswith("_total") or "_netstat_" in metric
            with f.open() as fh:
                reader = csv.reader(fh)
                header = next(reader, None)
                if not header:
                    continue
                data = [(_ts(r[0]), r[1:]) for r in reader if r]
            for i, col in enumerate(header[1:]):
                dev = col.split("{", 1)[0]
                if dev not in self.devices:
                    continue
                pts = [
                    (t, float(v[i]))
                    for t, v in data
                    if i < len(v) and v[i] not in ("", "NaN")
                ]
                pre = [p for p in pts if p[0] < self.alert]
                post = [p for p in pts if p[0] >= self.alert]
                if len(pre) < 2 or len(post) < 2:
                    continue
                if counter:
                    b = (pre[-1][1] - pre[0][1]) / max(1e-9, pre[-1][0] - pre[0][0])
                    a = (post[-1][1] - post[0][1]) / max(1e-9, post[-1][0] - post[0][0])
                    if b == 0 and a == 0:
                        continue
                else:
                    b = statistics.fmean(v for _, v in pre)
                    a = statistics.fmean(v for _, v in post)
                    if b == a:
                        continue
                series = col[len(dev) :] or ""
                rows[dev].append((metric.removeprefix("node_"), series, b, a, counter))
        self._prom = rows
        return rows

    def telemetry_view(self, dev: str) -> str | None:
        rows = self.prometheus().get(dev)
        if not rows:
            return None
        lines = [
            "metric | series | before alert | after alert   (counters: per second; gauges: mean)"
        ]
        for metric, series, b, a, _ in sorted(rows)[:TELEMETRY_ROWS]:
            lines.append(f"{metric} | {series or '-'} | {b:.3g} | {a:.3g}")
        if len(rows) > TELEMETRY_ROWS:
            lines.append(f"[... {len(rows) - TELEMETRY_ROWS} more changing series]")
        return "\n".join(lines)

    def syslog_view(self, dev: str) -> str | None:
        f = self.dir / "telemetry" / "syslog.log"
        if not f.exists():
            return None
        lines = []
        for line in f.read_text().splitlines():
            parts = line.split(" ", 2)
            if len(parts) == 3 and parts[1] == dev:
                lines.append(f"{self.rel(_ts(parts[0]))} {parts[2]}")
        return "\n".join(lines) if lines else None

    def flow_view(self, dev: str) -> str | None:
        f = self.dir / "telemetry" / "netflow.csv"
        if not f.exists() or f.read_text(errors="replace").startswith("("):
            return None
        agg: dict[tuple, list[float]] = collections.defaultdict(lambda: [0.0, 0.0])
        with f.open() as fh:
            for r in csv.DictReader(fh):
                if r.get("exporter") != dev:
                    continue
                t = _ts(r["first_seen"].replace(" ", "T") + "+00:00")
                key = (r["src_ip"], r["dst_ip"], r["proto"], r["dst_port"])
                agg[key][0 if t < self.alert else 1] += float(r["bytes"])
        if not agg:
            return None
        top = sorted(agg.items(), key=lambda kv: -sum(kv[1]))[:FLOW_ROWS]
        lines = ["src -> dst proto dport | bytes before alert | bytes after alert"]
        lines += [
            f"{s} -> {d} {p} {port} | {b:.0f} | {a:.0f}"
            for (s, d, p, port), (b, a) in top
        ]
        return "\n".join(lines)

    def pool(self) -> dict[str, list[str]]:
        """All view names per device, including derived ones."""
        if getattr(self, "_pool", None) is not None:
            return self._pool
        out = {}
        for dev in self.devices:
            names = list(self.views.get(dev, {}))
            for name, fn in (
                ("counters", self.telemetry_view),
                ("syslog", self.syslog_view),
                ("flows", self.flow_view),
            ):
                if fn(dev):
                    names.append(name)
            names = [n for n in names if len(self.clean(dev, n)) >= MIN_VIEW_TEXT]
            if names:
                out[dev] = names
        # A view with the same text on every device that has it says nothing
        # about any one device (package defaults, shared configs).
        holders = collections.defaultdict(list)
        for dev, names in out.items():
            for n in names:
                holders[n].append(dev)
        for n, devs in holders.items():
            if len(devs) >= 3 and len({self.clean(d, n) for d in devs}) == 1:
                for d in devs:
                    out[d].remove(n)
        self._pool = {d: n for d, n in out.items() if n}
        return self._pool

    def clean(self, dev: str, view: str) -> str:
        """Normalized text of a view, for comparisons."""
        key = (dev, view)
        cache = self.__dict__.setdefault("_clean", {})
        if key not in cache:
            text = collapse_duplicates(
                normalize(self.view_text(dev, view), self.window)
            )
            cache[key] = re.sub(r"(?:MAC|KEY)_\d+|\s+", " ", text).strip()
        return cache[key]

    def view_text(self, dev: str, view: str) -> str:
        derived = {
            "counters": self.telemetry_view,
            "syslog": self.syslog_view,
            "flows": self.flow_view,
        }
        if view in derived:
            return derived[view](dev) or "(no data)"
        raw = self.views[dev][view].read_text(errors="replace")
        return compact_json(raw) or raw

    # -- network-wide tests ----------------------------------------------------
    def network_tests(self) -> str:
        parts = []
        f = self.dir / "probes" / "pingmesh.jsonl"
        if f.exists():
            loss: dict[tuple, list[list]] = collections.defaultdict(
                lambda: [[], [], [], []]
            )
            for line in f.read_text().splitlines():
                rec = json.loads(line)
                when = 0 if _ts(rec["time"]) < self.alert else 1
                for row in rec.get("results") or []:
                    if row.get("loss_percent") is None:
                        continue
                    cell = loss[(row.get("source"), row.get("target"))]
                    cell[when].append(float(row["loss_percent"]))
                    if row.get("rtt_avg_ms") is not None:
                        cell[2 + when].append(float(row["rtt_avg_ms"]))
            if loss:
                lines = [
                    "source -> target | loss % before / after alert | RTT ms before / after alert"
                ]

                def fmt(xs: list[float], spec: str) -> str:
                    return format(statistics.fmean(xs), spec) if xs else "-"

                for (s, t), (b, a, rb, ra) in sorted(
                    loss.items(), key=lambda kv: (str(kv[0][0]), str(kv[0][1]))
                ):
                    lines.append(
                        f"{s} -> {t} | {fmt(b, '.0f')} / {fmt(a, '.0f')} | {fmt(rb, '.1f')} / {fmt(ra, '.1f')}"
                    )
                parts.append("### ping mesh\n" + "\n".join(lines))
        f = self.dir / "probes" / "http_dns.jsonl"
        if f.exists():
            agg: dict[tuple, list[list[str]]] = collections.defaultdict(
                lambda: [[], []]
            )
            for line in f.read_text().splitlines():
                r = json.loads(line)
                when = 0 if _ts(r["time"]) < self.alert else 1
                if r["kind"] == "http":
                    agg[("web", r["source"], r["target"])][when].append(
                        r.get("code", "?")
                    )
                else:
                    agg[("dns", r["source"], f"{r['name']} via {r['server']}")][
                        when
                    ].append(r.get("status", "?"))
            if agg:
                lines = ["check source -> target | results before alert | after alert"]

                def counts(xs: list[str]) -> str:
                    pairs = collections.Counter(xs).most_common()
                    return ", ".join(f"{k} x{n}" for k, n in pairs) or "-"

                for (kind, s, t), (b, a) in sorted(agg.items()):
                    lines.append(f"{kind} {s} -> {t} | {counts(b)} | {counts(a)}")
                parts.append("### web and DNS checks\n" + "\n".join(lines))
        f = self.dir / "probes" / "iperf.jsonl"
        if f.exists():
            lines = ["time | source -> target | received Mbit/s | retransmits"]
            for line in f.read_text().splitlines():
                r = json.loads(line)
                lines.append(
                    f"{self.rel(_ts(r['time']))} | {r['source']} -> {r['target']} | {r.get('receiver_mbps') or 'failed'} | {r.get('retransmits') if r.get('retransmits') is not None else '-'}"
                )
            parts.append("### throughput tests\n" + "\n".join(lines))
        return "\n\n".join(parts)


# ------------------------------------------------------------------ selection
Pattern = list[list[str]]  # view names per device of one evidence group


def pattern_of(evidence: list[tuple[str, str]]) -> Pattern:
    per_dev: dict[str, list[str]] = collections.defaultdict(list)
    for dev, view in evidence:
        per_dev[dev].append(view)
    return [sorted(v) for v in per_dev.values()]


def realize(
    task: Task, pattern: Pattern, used: set[str], rng: random.Random
) -> list[tuple[str, list[str]]] | None:
    """Place a pattern on unused devices of ``task``; ``None`` if it cannot fit."""
    pool = task.pool()
    placed: list[tuple[str, list[str]]] = []
    taken = set(used)
    for names in pattern:
        options = [
            (len(set(names) & set(pool[d])), d)
            for d in pool
            if d not in taken and set(names) & set(pool[d])
        ]
        if not options:
            return None
        best = max(n for n, _ in options)
        dev = rng.choice([d for n, d in options if n == best])
        placed.append((dev, [v for v in names if v in pool[dev]]))
        taken.add(dev)
    return placed


def mirror(
    task: Task,
    spec: list[tuple[str, list[str]]],
    used: set[str],
    room: int,
    rng: random.Random,
) -> list[tuple[str, list[str]]]:
    """Peers that show the same views as each device of ``spec``."""
    pool = task.pool()
    out = []
    taken = set(used) | {d for d, _ in spec}
    for dev, views in spec:
        role = task.devices[dev]["role"]
        cands = [d for d in pool if d not in taken and set(views) & set(pool[d])]
        rng.shuffle(cands)
        cands.sort(
            key=lambda d: (
                task.devices[d]["role"] != role,
                -len(set(views) & set(pool[d])),
            )
        )
        for peer in cands[:MIRRORS]:
            if len(out) >= room:
                return out
            out.append((peer, [v for v in views if v in pool[peer]]))
            taken.add(peer)
    return out


def control_plane(task: Task, rng: random.Random) -> list[tuple[str, list[str]]]:
    """Controllers that alone hold a view; shown in every prompt of the network.

    Each adds one of those views, chosen at random, and leaves its other
    slots to groups and fill.
    """
    pool = task.pool()
    holders = collections.Counter(v for names in pool.values() for v in set(names))
    out = []
    for dev, names in pool.items():
        if task.devices[dev]["role"] != "controller":
            continue
        only = [v for v in names if holders[v] == 1]
        if only:
            out.append((dev, [rng.choice(only)]))
    return out


def select(
    task: Task,
    evidence: list[tuple[str, str]],
    patterns: list[Pattern],
    rng: random.Random,
) -> tuple[dict[str, list[str]], dict[str, set[str]]]:
    """Devices and their views, plus each device's protected (group) views.

    Every prompt holds two groups: the evidence and one decoy for a faulty
    task, two decoys otherwise. Decoys reuse real evidence patterns, and every
    group's views are mirrored on peers.
    """
    pool = task.pool()
    group_room = int(DEVICES_PER_PROMPT * GROUP_DEVICE_SHARE)
    chosen: dict[str, list[str]] = {}
    for dev, views in control_plane(task, rng):
        chosen[dev] = list(views)
    specs = []
    real = [(d, v) for d, v in pattern_to_spec(evidence) if d in pool]
    if real:
        specs.append(real)
    tries = 0
    while len(specs) < 2 and tries < 50:
        tries += 1
        placed = realize(
            task,
            rng.choice(patterns),
            set(chosen) | {d for sp in specs for d, _ in sp},
            rng,
        )
        if (
            placed
            and len(placed) + len(chosen) + sum(len(sp) for sp in specs) <= group_room
        ):
            specs.append(placed)
    for spec in specs:
        for dev, views in spec:
            chosen.setdefault(dev, [])
            chosen[dev] += [v for v in views if v not in chosen[dev]]
        room = group_room - len(chosen)
        for dev, views in mirror(task, spec, set(chosen), max(0, room), rng):
            chosen[dev] = list(views)
    chosen = {d: v[:VIEWS_PER_DEVICE] for d, v in chosen.items()}
    protected = {d: set(v) for d, v in chosen.items()}
    others = [d for d in pool if d not in chosen]
    rng.shuffle(others)
    for d in others[: max(0, DEVICES_PER_PROMPT - len(chosen))]:
        chosen[d] = []
    for dev, views in chosen.items():
        rest = [v for v in pool[dev] if v not in views]
        rng.shuffle(rest)
        views += rest[: VIEWS_PER_DEVICE - len(views)]
        rng.shuffle(views)
    devs = list(chosen)
    rng.shuffle(devs)
    return {d: chosen[d] for d in devs}, protected


def pattern_to_spec(evidence: list[tuple[str, str]]) -> list[tuple[str, list[str]]]:
    per_dev: dict[str, list[str]] = collections.defaultdict(list)
    for dev, view in evidence:
        per_dev[dev].append(view)
    return list(per_dev.items())


# ------------------------------------------------------------------- assembly
def _fit(views: dict[str, str], keep: set[str], limit: int) -> dict[str, str]:
    """Shrink a device's views to ``limit`` characters, fill views first."""
    fill = {v: t for v, t in views.items() if v not in keep}
    group = {v: t for v, t in views.items() if v in keep}
    over = sum(len(t) for t in views.values()) - limit
    fill_room = sum(max(0, len(t) - MIN_FILL_CHARS) for t in fill.values())
    if fill_room:
        take = min(over, fill_room) / fill_room
        fill = {
            v: cap(t, len(t) - int(max(0, len(t) - MIN_FILL_CHARS) * take))
            for v, t in fill.items()
        }
        over -= min(over, fill_room)
    if over > 0 and group:
        total = sum(len(t) for t in group.values())
        scale = max(0.0, (total - over) / total)
        group = {
            v: cap(t, max(MIN_GROUP_CHARS, int(len(t) * scale)))
            for v, t in group.items()
        }
    return {v: (group.get(v) or fill.get(v)) for v in views}


def _percentile(values: list[int], pct: int) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * pct / 100))]


def render(
    task: Task,
    chosen: dict[str, list[str]],
    protected: dict[str, set[str]],
    view_chars: int,
    pseudo: Pseudonyms,
) -> tuple[str, dict]:
    texts: dict[str, dict[str, str]] = {}
    for dev, views in chosen.items():
        texts[dev] = {}
        for view in views:
            text = pseudo.apply(task.view_text(dev, view))
            text = normalize(text, task.window)
            texts[dev][view] = cap(collapse_duplicates(text).strip(), view_chars)
    # Keep text per device similar: no device gets more text than a low
    # percentile of the devices in the prompt; larger devices give up text in
    # proportion to each view, so most devices end up the same size.
    totals = {dev: sum(len(t) for t in views.values()) for dev, views in texts.items()}
    limit = _percentile(list(totals.values()), DEVICE_TEXT_PERCENTILE) if totals else 0
    # Never below what the most protected device keeps, so it can tie with others.
    most = max((len(p) for p in protected.values()), default=0)
    limit = max(
        limit, most * MIN_GROUP_CHARS + (VIEWS_PER_DEVICE - most) * MIN_FILL_CHARS
    )
    blocks, sizes = [], {}
    for dev, views in texts.items():
        if totals[dev] > limit > 0:
            views = _fit(views, protected.get(dev, set()), int(limit))
        d = task.devices[dev]
        caps = ", ".join(c for c in d["capabilities"] if c != "linux") or "-"
        body = [f"\n### device {dev} (role: {d['role']}; capabilities: {caps})"]
        body += [f"--- {view} ---\n{text}" for view, text in views.items()]
        block = "\n".join(body) + "\n"
        sizes[dev] = len(block)
        blocks.append(block)
    return "".join(blocks), sizes


def build(
    task: Task,
    evidence: list[tuple[str, str]],
    patterns: list[Pattern],
    rng: random.Random,
    faults: str,
    enc,
) -> tuple[str, dict]:
    chosen, protected = select(task, evidence, patterns, rng)
    pseudo = Pseudonyms()
    description = task.info["description"]
    tests = normalize(pseudo.apply(task.network_tests()), task.window)
    head = (
        HEADER.format(description=description)
        + "\n## Network tests\n"
        + tests
        + "\n\n## Devices\n"
    )
    foot = FOOTER.format(faults=faults)
    view_chars = START_VIEW_CHARS
    while True:
        body, sizes = render(task, chosen, protected, view_chars, pseudo)
        prompt = head + body + foot
        tokens = len(enc.encode(prompt))
        if tokens <= TARGET_TOKENS or view_chars <= MIN_VIEW_CHARS:
            break
        view_chars = int(view_chars * 0.85)
    return prompt, {
        "chosen": chosen,
        "tokens": tokens,
        "view_chars": view_chars,
        "chars_by_device": sizes,
    }


# ------------------------------------------------------------------------ QA
def qa(task: Task, evidence, meta, prompt) -> dict:
    faulty = task.faulty_devices
    shown = set(meta["chosen"])
    proof = [(d, v) for d, v in evidence if v in meta["chosen"].get(d, [])]

    def guess(counter: dict[str, float]) -> float | None:
        if not faulty or not counter:
            return None
        top = max(counter.values())
        tied = [d for d, c in counter.items() if c >= top * (1 - TIE_TOLERANCE)]
        return sum(d in faulty for d in tied) / len(tied)

    counts = {d: len(v) for d, v in meta["chosen"].items()}
    freq = collections.Counter(v for views in meta["chosen"].values() for v in views)
    top_view = max(freq.values())
    repeated = {
        d: max(freq[v] for v in views) == top_view
        for d, views in meta["chosen"].items()
    }
    return {
        "proof_views": [f"{d}/{v}" for d, v in evidence],
        "proof_present": len(proof) == len(evidence) if evidence else None,
        "faulty_shown": (faulty <= shown) if faulty else None,
        "most_views_guess_acc": guess(counts),
        "most_chars_guess_acc": guess(meta["chars_by_device"]),
        "repeated_view_guess_acc": guess({d: float(r) for d, r in repeated.items()}),
        "top_view": freq.most_common(1)[0][0],
        "top_view_count": top_view,
        "random_guess_acc": len(faulty & shown) / len(shown) if faulty else None,
    }


TRAINING_FIELDS = ("id", "task_id", "sample", "network", "fault_type", "tokens")


def write_outputs(root: Path, name: str, rows: list[dict]) -> None:
    """Training file, and per task the readable samples and their build checks.

    prompts_<name>.jsonl uses the prompt-completion chat format (Hugging Face
    TRL): ``prompt`` is the user message, ``completion`` the reference answer
    as an assistant message, and ``answer`` the same answer as an object for
    reward functions. Sample files hold the prompt only. Build checks name the
    faulty device, so they stay out of the model input.
    """
    with (root / f"prompts_{name}.jsonl").open("w") as fh:
        for r in rows:
            example = {k: r[k] for k in TRAINING_FIELDS}
            example["prompt"] = [{"role": "user", "content": r["prompt"]}]
            example["completion"] = [
                {"role": "assistant", "content": json.dumps(r["answer"])}
            ]
            example["answer"] = r["answer"]
            fh.write(json.dumps(example, ensure_ascii=False) + "\n")
    by_task: dict[str, list[dict]] = collections.defaultdict(list)
    for r in rows:
        by_task[r["path"]].append(r)
    for path, task_rows in by_task.items():
        folder = root / path / f"prompts_{name}"
        if folder.exists():
            shutil.rmtree(folder)
        folder.mkdir()
        with (folder / "build_checks.jsonl").open("w") as fh:
            for r in task_rows:
                checks = {
                    k: v for k, v in r.items() if k not in ("prompt", "answer", "path")
                }
                fh.write(json.dumps(checks, ensure_ascii=False) + "\n")
        for r in task_rows:
            (folder / f"sample_{r['sample']:02d}.txt").write_text(r["prompt"])


def main() -> None:
    import tiktoken

    from nika.workflows.agent.submission import fault_candidates, ownership_entries

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("dataset", type=Path)
    parser.add_argument(
        "--name",
        default=BUDGET_NAME,
        help="token budget name used in the output names (prompts_<name>)",
    )
    parser.add_argument(
        "--samples",
        type=int,
        default=10,
        help="prompts per task, each a different sample",
    )
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()
    enc = tiktoken.get_encoding(ENCODING)
    index = list(csv.DictReader((args.dataset / "index.csv").open()))
    tasks = [Task(args.dataset, r["task_id"], r["path"]) for r in index]
    evidence = {t.id: t.evidence() if t.label["is_anomaly"] else [] for t in tasks}
    # Real evidence patterns, reused as decoys in every prompt.
    patterns = [pattern_of(evidence[t.id]) for t in tasks if evidence[t.id]]
    rows, review = [], collections.defaultdict(list)
    for t in tasks:
        faults = "\n".join(
            f"- {o['id']}: {o['description']}"
            for o in ownership_entries(fault_candidates(None), t.info.get("network"))
        )
        answer = {
            "is_anomaly": t.label["is_anomaly"],
            "root_causes": [
                {"resource_id": c["resource_id"], "fault_type": c["fault_type"]}
                for c in t.label["root_causes"]
            ],
        }
        fault_type = (
            "+".join(sorted({c["fault_type"] for c in answer["root_causes"]}))
            or "healthy"
        )
        for v in range(args.samples):
            rng = random.Random(
                int(
                    hashlib.sha256(f"{args.seed}:{t.id}:{v}".encode()).hexdigest()[:12],
                    16,
                )
            )
            prompt, meta = build(t, evidence[t.id], patterns, rng, faults, enc)
            checks = qa(t, evidence[t.id], meta, prompt)
            row = {
                "id": f"{t.id}__sample_{v + 1:02d}",
                "task_id": t.id,
                "sample": v + 1,
                "network": t.info.get("network"),
                "fault_type": fault_type,
                "path": t.path,
                "prompt": prompt,
                "answer": answer,
                "tokens": meta["tokens"],
                "devices": list(meta["chosen"]),
                "views_per_device": len(next(iter(meta["chosen"].values()))),
                "view_chars": meta["view_chars"],
                **checks,
            }
            rows.append(row)
            review[t.id].append(row)
    write_outputs(args.dataset, args.name, rows)
    print(f"{'task':28s} n  tokens min/max  proof  views  guess views/chars/random")
    for tid, lst in review.items():
        tok = [r["tokens"] for r in lst]
        pp = [r["proof_present"] for r in lst if r["proof_present"] is not None]

        def g(key: str, lst=lst) -> float:
            vals = [r[key] for r in lst if r[key] is not None]
            return statistics.fmean(vals) if vals else float("nan")

        print(
            f"{tid:28s} {len(lst)}  {min(tok):6d}/{max(tok):6d}  {sum(pp)}/{len(pp) if pp else '-'}"
            f"  {lst[0]['views_per_device']}  {g('most_views_guess_acc'):.2f}/{g('most_chars_guess_acc'):.2f}/{g('random_guess_acc'):.2f}"
        )


if __name__ == "__main__":
    main()
