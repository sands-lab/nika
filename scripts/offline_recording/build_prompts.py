"""Build prompts within a token budget from an exported dataset.

Each prompt is built from one recorded task: the network description, a
balanced sample of the recorded evidence, network-wide test summaries, the
fault types, and the answer format.

* Evidence: the views that prove the injected fault (``evidence_views`` in
  answer.json, or NIKA's oracle playbook when the dataset lacks them) are
  always included.
* Mirrors: the same views are shown for up to two peer devices of the same
  role, so a view's presence never singles out the faulty device.
* Decoys: evidence patterns of faults recorded in the same deployment, in the
  dataset's proportions, placed on other devices and mirrored the same way.
  Faulty tasks get one decoy group, healthy tasks two.
* Distractors: other devices and other views are sampled at random from the
  whole recording.
* Balance: every device in a prompt shows the same number of views, and every
  view is capped at the same size. A smaller budget drops devices (distractors
  first, then decoys) instead of cutting views below the evidence floor.

    uv run --with tiktoken python build_prompts.py <dataset> --max-tokens 16000

Needs only this file and prompt_text.py when the dataset stores evidence views
and fault_types.json. Writes into the dataset folder: ``prompts_16k.jsonl``
with every sample, and for each task ``incidents/<fault_type>/<task_id>/prompts_16k/``
with the readable samples and their build checks.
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

MAX_TOKENS = 20_000  # default budget; --max-tokens sets another
TOKEN_MARGIN = 0.95  # prompts aim at 95% of the budget, for tokenizer differences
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
NO_SYSLOG = "(no log lines from this device during the recording)"
MIN_VIEW_TEXT = 60  # shorter views are empty or near-empty and never sampled
GROUP_DEVICE_SHARE = 0.75  # at most this share of a prompt's devices are in groups
# Group views (evidence, its mirrors, healthy look-alikes) keep at least this.
MIN_GROUP_CHARS = 2_500
TIE_TOLERANCE = 0.05  # sizes within 5% of the largest count as tied in QA
# Balance check: selections drawn per task, and the gap that flags a view kind
# or role. With 200 draws per side, sampling noise alone has a standard
# deviation of at most 0.05 (at a share of 0.5), so 0.15 is three of them.
BALANCE_DRAWS = 200
BALANCE_GAP = 0.15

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
# Nokia SR Linux CLI commands -> recorded SR Linux views.
SRL_COMMAND_VIEWS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"isis adjacency|ospf neighbor"), "srl_igp"),
    (re.compile(r"bgp neighbor"), "srl_bgp"),
    (re.compile(r"route-table"), "srl_routes"),
    (re.compile(r"\bacl\b"), "srl_acl"),
    (re.compile(r"\binterface\b"), "srl_interfaces"),
    (re.compile(r"protocols"), "srl_config"),
]
# Tools that run a vendor CLI on the named device, and how its commands map.
DEVICE_CLI_VIEWS = {"srl_exec_cli": SRL_COMMAND_VIEWS}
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
        # Set by main(): every device forwards syslog, so when the network's
        # recordings hold syslog at all, each device shows a syslog view, empty or not.
        self.syslog_everywhere = False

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
        """(device, view) pairs that prove the fault.

        Read from ``evidence_views`` in answer.json when the export stored
        them; otherwise derived from NIKA's oracle playbook.
        """
        if "evidence_views" in self.label:
            pairs = [tuple(e.split("/", 1)) for e in self.label["evidence_views"]]
            return [(d, v) for d, v in pairs if v in self.views.get(d, {})]
        return self.oracle_evidence()

    def oracle_evidence(self) -> list[tuple[str, str]]:
        """(device, view) pairs that hold the oracle's evidence (needs NIKA)."""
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
                command = str(args.get("command", ""))
                if step.tool in DEVICE_CLI_VIEWS:
                    dev = args.get("device_name") or args.get("host_name")
                    table = DEVICE_CLI_VIEWS[step.tool]
                else:
                    dev = args.get("host_name")
                    srl = re.search(r"\bsr_cli\b", command)
                    table = SRL_COMMAND_VIEWS if srl else COMMAND_VIEWS
                if step.tool not in DEVICE_CLI_VIEWS and step.tool != "exec_shell":
                    continue
                if dev not in self.views:
                    continue
                for pattern, view in table:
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
        if lines:
            return "\n".join(lines)
        return NO_SYSLOG if self.syslog_everywhere else None

    def has_syslog_lines(self) -> bool:
        f = self.dir / "telemetry" / "syslog.log"
        return f.exists() and bool(f.read_text().strip())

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
            names = [
                n
                for n in names
                if len(self.clean(dev, n)) >= MIN_VIEW_TEXT or self.always_shown(n)
            ]
            if names:
                out[dev] = names
        # A view with the same text on every device that has it says nothing
        # about any one device (package defaults, shared configs).
        holders = collections.defaultdict(list)
        for dev, names in out.items():
            for n in names:
                holders[n].append(dev)
        for n, devs in holders.items():
            if (
                len(devs) >= 3
                and not self.always_shown(n)
                and len({self.clean(d, n) for d in devs}) == 1
            ):
                for d in devs:
                    out[d].remove(n)
        self._pool = {d: n for d, n in out.items() if n}
        return self._pool

    def always_shown(self, view: str) -> bool:
        """Views every device has, whatever their text; dropping the empty or
        shared ones would make the view itself a hint."""
        return view == "syslog" and self.syslog_everywhere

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
Pattern = list[tuple[str, list[str]]]  # (role, view names) per device of a group
Spec = list[tuple[str, list[str]]]  # (device, view names) of placed devices


def deployment(task: Task) -> tuple:
    """Network plus its devices and their capabilities; tasks that share it share files."""
    devices = tuple(
        sorted((d["name"], *sorted(d["capabilities"])) for d in task.info["devices"])
    )
    return task.info.get("network"), devices


def deployment_name(task: Task) -> str:
    caps = {c for d in task.info["devices"] for c in d["capabilities"]} - {"linux"}
    return f"{task.info.get('network')} ({', '.join(sorted(caps)) or '-'})"


def pattern_of(task: Task, evidence: list[tuple[str, str]]) -> Pattern:
    return [
        (task.devices[dev]["role"], sorted(views))
        for dev, views in pattern_to_spec(evidence)
    ]


def realize(
    task: Task, pattern: Pattern, used: set[str], rng: random.Random
) -> Spec | None:
    """Place a pattern on unused devices of ``task``; ``None`` if it cannot fit.

    Each pattern device goes to the device that shows most of its views,
    preferring the pattern device's role.
    """
    pool = task.pool()
    placed: Spec = []
    taken = set(used)
    for role, names in pattern:
        options = [
            ((len(set(names) & set(pool[d])), task.devices[d]["role"] == role), d)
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
    task: Task, spec: Spec, used: set[str], room: int, rng: random.Random
) -> Spec:
    """Peers that show the same views as each device of ``spec``.

    Every device gets its first peer before any gets its second.
    """
    pool = task.pool()
    out: Spec = []
    taken = set(used) | {d for d, _ in spec}
    ranked = []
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
        ranked.append((views, cands))
    for _ in range(MIRRORS):
        for views, cands in ranked:
            peer = next((d for d in cands if d not in taken), None)
            if peer is None:
                continue
            if len(out) >= room:
                return out
            out.append((peer, [v for v in views if v in pool[peer]]))
            taken.add(peer)
    return out


def control_plane(task: Task, rng: random.Random) -> Spec:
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


class Selection:
    """Devices of one prompt, their views, and the order they leave in to fit a budget.

    ``tiers`` lists device sets from the first to drop to the last: fill
    devices, the second group's peers, the second group, and the first group's
    peers. The first group (the evidence, or a decoy in a healthy task) and the
    controllers always stay.
    """

    def __init__(self, views, protected, tiers, groups, first_peers) -> None:
        self.views: dict[str, list[str]] = views
        self.protected: dict[str, set[str]] = protected
        # (devices, whether dropping them removes a group)
        self.tiers: list[tuple[list[str], bool]] = tiers
        self.groups: int = groups  # groups placed (evidence and decoys)
        self.first_peers: list[str] = first_peers

    def keep(self, dropped: int) -> tuple[dict[str, list[str]], int]:
        """Views of the devices left after dropping the first ``dropped`` tiers,
        and the number of groups still shown."""
        gone = {d for devs, _ in self.tiers[:dropped] for d in devs}
        lost = sum(ends for _, ends in self.tiers[:dropped])
        views = {d: v for d, v in self.views.items() if d not in gone}
        return views, self.groups - lost


def select(
    task: Task,
    evidence: list[tuple[str, str]],
    patterns: list[Pattern],
    rng: random.Random,
) -> Selection:
    """Devices and their views, each device's protected (group) views, and drop order.

    Every prompt holds two groups: the evidence and one decoy for a faulty
    task, two decoys otherwise. Decoys reuse real evidence patterns, and every
    group's views are mirrored on peers.
    """
    pool = task.pool()
    group_room = int(DEVICES_PER_PROMPT * GROUP_DEVICE_SHARE)
    chosen: dict[str, list[str]] = {}
    for dev, views in control_plane(task, rng):
        chosen[dev] = list(views)
    fixed = set(chosen)
    specs: list[Spec] = []
    real = [(d, v) for d, v in pattern_to_spec(evidence) if d in pool]
    if real:
        specs.append(real)
    tries = 0
    # Decoys may land on controllers, as the evidence does.
    while len(specs) < 2 and patterns and tries < 50:
        tries += 1
        grouped = {d for sp in specs for d, _ in sp}
        placed = realize(task, rng.choice(patterns), grouped, rng)
        if placed and len(fixed | grouped | {d for d, _ in placed}) <= group_room:
            specs.append(placed)
    members: list[tuple[list[str], list[str]]] = []  # (core, peers) per group
    for spec in specs:
        for dev, views in spec:
            chosen.setdefault(dev, [])
            chosen[dev] += [v for v in views if v not in chosen[dev]]
    for spec in specs:
        room = group_room - len(chosen)
        # Peers never reuse a device of any group.
        peers = mirror(task, spec, set(chosen), max(0, room), rng)
        for dev, views in peers:
            chosen[dev] = list(views)
        members.append(([d for d, _ in spec if d not in fixed], [d for d, _ in peers]))
    chosen = {d: v[:VIEWS_PER_DEVICE] for d, v in chosen.items()}
    protected = {d: set(v) for d, v in chosen.items()}
    others = [d for d in pool if d not in chosen]
    rng.shuffle(others)
    fill = others[: max(0, DEVICES_PER_PROMPT - len(chosen))]
    for d in fill:
        chosen[d] = []
    for dev, views in chosen.items():
        rest = [v for v in pool[dev] if v not in views]
        rng.shuffle(rest)
        views += rest[: VIEWS_PER_DEVICE - len(views)]
        rng.shuffle(views)
    devs = list(chosen)
    rng.shuffle(devs)
    # Peers leave one at a time, second peers first. A group device that is
    # also a controller stays with the controllers.
    tiers = [([d], False) for d in fill]
    if len(members) > 1:
        tiers += [([d], False) for d in reversed(members[1][1])]
        tiers.append((members[1][0], True))
    if members:
        tiers += [([d], False) for d in reversed(members[0][1])]
    return Selection(
        {d: chosen[d] for d in devs},
        protected,
        tiers,
        len(specs),
        members[0][1] if members else [],
    )


def pattern_to_spec(evidence: list[tuple[str, str]]) -> Spec:
    per_dev: dict[str, list[str]] = collections.defaultdict(list)
    for dev, view in evidence:
        per_dev[dev].append(view)
    return list(per_dev.items())


# ------------------------------------------------------------------- assembly
def _fit(
    views: dict[str, str], keep: set[str], limit: int, group_chars: int
) -> dict[str, str]:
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
            v: cap(t, max(group_chars, int(len(t) * scale))) for v, t in group.items()
        }
    return {v: (group.get(v) or fill.get(v)) for v in views}


def _percentile(values: list[int], pct: int) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * pct / 100))]


def clean_views(
    task: Task, chosen: dict[str, list[str]], pseudo: Pseudonyms
) -> dict[str, dict[str, str]]:
    """Masked, pseudonymized, uncut text of each chosen view."""
    return {
        dev: {
            view: collapse_duplicates(
                normalize(pseudo.apply(task.view_text(dev, view)), task.window)
            ).strip()
            for view in views
        }
        for dev, views in chosen.items()
    }


def render(
    task: Task,
    full: dict[str, dict[str, str]],
    protected: dict[str, set[str]],
    view_chars: int,
    group_chars: int = MIN_GROUP_CHARS,
) -> tuple[str, dict]:
    """Device blocks with views cut to ``view_chars``; group views keep at
    least ``group_chars``."""
    texts = {
        dev: {
            view: cap(
                text,
                max(view_chars, group_chars)
                if view in protected.get(dev, ())
                else view_chars,
            )
            for view, text in views.items()
        }
        for dev, views in full.items()
    }
    # Keep text per device similar: no device gets more text than a low
    # percentile of the devices in the prompt; larger devices give up text in
    # proportion to each view, so most devices end up the same size.
    totals = {dev: sum(len(t) for t in views.values()) for dev, views in texts.items()}
    limit = _percentile(list(totals.values()), DEVICE_TEXT_PERCENTILE) if totals else 0
    # Never below what the most protected device keeps, so it can tie with others.
    most = max((len(p) for p in protected.values()), default=0)
    limit = max(
        limit,
        most * min(group_chars, view_chars)
        + (VIEWS_PER_DEVICE - most) * MIN_FILL_CHARS,
    )
    blocks, sizes = [], {}
    for dev, views in texts.items():
        if totals[dev] > limit > 0:
            views = _fit(views, protected.get(dev, set()), int(limit), group_chars)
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
    max_tokens: int,
) -> tuple[str | None, dict]:
    """One prompt within ``max_tokens``, or ``None`` if not even the evidence fits.

    Views start at START_VIEW_CHARS and shrink down to MIN_GROUP_CHARS, which
    keeps the evidence intact. When the devices do not fit at that size,
    devices leave in the selection's drop order, so every view keeps the same
    size floor and no device stands out by its amount of text. Only when the
    first group alone does not fit do views shrink further, to MIN_VIEW_CHARS.
    """
    sel = select(task, evidence, patterns, rng)
    target = int(max_tokens * TOKEN_MARGIN)
    tests = task.network_tests()
    foot = FOOTER.format(faults=faults)
    texts: dict[int, tuple[str, dict]] = {}

    def attempt(dropped: int, view_chars: int, group_chars: int) -> dict:
        views, groups = sel.keep(dropped)
        if dropped not in texts:
            pseudo = Pseudonyms()  # fresh per device set, so names count from 1
            head = (
                HEADER.format(description=task.info["description"])
                + "\n## Network tests\n"
                + normalize(pseudo.apply(tests), task.window)
                + "\n\n## Devices\n"
            )
            texts[dropped] = (head, clean_views(task, views, pseudo))
        head, full = texts[dropped]
        body, sizes = render(task, full, sel.protected, view_chars, group_chars)
        prompt = head + body + foot
        return {
            "prompt": prompt,
            "chosen": views,
            "tokens": len(enc.encode(prompt)),
            "view_chars": view_chars,
            "group_chars": max(view_chars, group_chars),
            "chars_by_device": sizes,
            "groups_fitted": groups,
        }

    def shrink(dropped: int, start: int, floor: int) -> dict | None:
        """Largest views, from ``start`` down to ``floor``, that fit."""
        view_chars = start
        while True:
            got = attempt(dropped, max(view_chars, floor), floor)
            if got["tokens"] <= target:
                return got
            if view_chars <= floor:
                return None
            view_chars = int(view_chars * 0.85)

    fitted = None
    for dropped in range(len(sel.tiers) + 1):
        if attempt(dropped, MIN_GROUP_CHARS, MIN_GROUP_CHARS)["tokens"] <= target:
            fitted = shrink(dropped, START_VIEW_CHARS, MIN_GROUP_CHARS)
            break
    if fitted is None:  # the first group alone is too large: cut its views too
        fitted = shrink(len(sel.tiers), MIN_GROUP_CHARS, MIN_VIEW_CHARS)
    meta = fitted or {"chosen": {}, "tokens": None, "view_chars": None}
    meta["groups_placed"] = sel.groups
    meta["first_group_peers"] = (
        f"{len(set(sel.first_peers) & set(meta['chosen']))}/{len(sel.first_peers)}"
    )
    meta["evidence_intact"] = (
        fitted is not None and fitted["group_chars"] >= MIN_GROUP_CHARS
    )
    return meta.pop("prompt", None), meta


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


def balance(rows: list[dict]) -> list[tuple[str, str, float, float, float]]:
    """Per deployment, how often fault and healthy prompts show each view kind and role.

    For a view kind: the share of prompts that show it. For a role: the mean
    share of a prompt's devices that have it. Returns (deployment, item,
    fault value, healthy value, gap) for deployments with both kinds of task,
    largest gaps first.
    """
    by_dep: dict[str, dict[bool, list[dict]]] = collections.defaultdict(
        lambda: {True: [], False: []}
    )
    for r in rows:
        by_dep[r["deployment"]][r["fault_type"] != "healthy"].append(r)
    out = []
    for dep, sides in by_dep.items():
        if not sides[True] or not sides[False]:
            continue

        def view_share(lst: list[dict], view: str) -> float:
            return statistics.fmean(
                any(view in vs for vs in r["views"].values()) for r in lst
            )

        def role_share(lst: list[dict], role: str) -> float:
            return statistics.fmean(
                sum(x == role for x in r["roles"].values()) / len(r["roles"])
                for r in lst
            )

        lists = sides[True] + sides[False]
        views = {v for r in lists for vs in r["views"].values() for v in vs}
        roles = {x for r in lists for x in r["roles"].values()}
        for item, share in [(f"view {v}", (view_share, v)) for v in views] + [
            (f"role {x}", (role_share, x)) for x in roles
        ]:
            fn, key = share
            f, h = fn(sides[True], key), fn(sides[False], key)
            out.append((dep, item, f, h, abs(f - h)))
    return sorted(out, key=lambda x: -x[4])


TRAINING_FIELDS = (
    "id",
    "task_id",
    "sample",
    "split",
    "network",
    "fault_type",
    "tokens",
)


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


def budget_name(max_tokens: int) -> str:
    """16000 -> "16k"; names the output files (prompts_16k.jsonl, prompts_16k/)."""
    return f"{max_tokens // 1000}k" if max_tokens % 1000 == 0 else str(max_tokens)


def fault_lists(root: Path, networks: set[str]) -> dict[str, str]:
    """The fault types listed in each network's prompts.

    Read from the dataset's fault_types.json when the export stored it;
    otherwise taken from NIKA's failure registry.
    """
    stored = root / "fault_types.json"
    if stored.exists():
        entries = json.loads(stored.read_text())
    else:
        from nika.workflows.agent.submission import fault_candidates, ownership_entries

        entries = {
            n: ownership_entries(fault_candidates(None), n) for n in sorted(networks)
        }
    return {
        n: "\n".join(f"- {o['id']}: {o['description']}" for o in entries.get(n, []))
        for n in networks
    }


def decoy_patterns(
    tasks: list[Task], evidence: dict[str, list[tuple[str, str]]]
) -> tuple[dict[tuple, list[Pattern]], list[str]]:
    """Decoy patterns per deployment, and the deployments that borrow all patterns.

    A deployment's decoys copy the evidence patterns of its own faults, one
    entry per faulty task, so decoys follow the dataset's fault mix. A
    deployment without a fault in the dataset uses the patterns of all faults.
    """
    own: dict[tuple, list[Pattern]] = collections.defaultdict(list)
    for t in tasks:
        if evidence[t.id]:
            own[deployment(t)].append(pattern_of(t, evidence[t.id]))
    every = [p for lst in own.values() for p in lst]
    out, borrowed = {}, []
    for t in tasks:
        dep = deployment(t)
        if dep not in out:
            out[dep] = own.get(dep) or every
            if not own.get(dep):
                borrowed.append(deployment_name(t))
    return out, borrowed


def main() -> None:
    import tiktoken

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("dataset", type=Path)
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=MAX_TOKENS,
        help="largest prompt in cl100k_base tokens; names the outputs (16000 -> prompts_16k)",
    )
    parser.add_argument(
        "--samples",
        type=int,
        default=10,
        help="prompts per task, each a different sample",
    )
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()
    name = budget_name(args.max_tokens)
    enc = tiktoken.get_encoding(ENCODING)
    index = list(csv.DictReader((args.dataset / "index.csv").open()))
    tasks = [Task(args.dataset, r["task_id"], r["path"]) for r in index]
    splits = {r["task_id"]: r["split"] for r in index if r.get("split")}
    logged = {deployment(t) for t in tasks if t.has_syslog_lines()}
    for t in tasks:
        t.syslog_everywhere = deployment(t) in logged
    evidence = {t.id: t.evidence() if t.label["is_anomaly"] else [] for t in tasks}
    patterns, borrowed = decoy_patterns(tasks, evidence)
    faults = fault_lists(args.dataset, {t.info.get("network") for t in tasks})
    rows, review = [], collections.defaultdict(list)
    warnings: dict[str, collections.Counter] = collections.defaultdict(
        collections.Counter
    )
    for t in tasks:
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
            prompt, meta = build(
                t,
                evidence[t.id],
                patterns[deployment(t)],
                rng,
                faults[t.info.get("network")],
                enc,
                args.max_tokens,
            )
            if prompt is None:
                warnings[t.id]["skipped: not even the evidence fits"] += 1
                continue
            groups = meta["groups_fitted"]
            decoys = groups - (1 if evidence[t.id] else 0)
            if groups < 2:
                cause = (
                    "budget too small"
                    if groups < meta["groups_placed"]
                    else "the pattern fits on the network only once"
                )
                warnings[t.id][f"only {decoys} decoy group(s) fit ({cause})"] += 1
            kept, placed = meta["first_group_peers"].split("/")
            if kept != placed:
                what = "evidence" if evidence[t.id] else "first decoy"
                warnings[t.id][f"{what} shown with fewer peers"] += 1
            if not meta["evidence_intact"]:
                warnings[t.id][f"group views cut below {MIN_GROUP_CHARS} chars"] += 1
            checks = qa(t, evidence[t.id], meta, prompt)
            row = {
                "id": f"{t.id}__sample_{v + 1:02d}",
                "task_id": t.id,
                "sample": v + 1,
                "network": t.info.get("network"),
                "deployment": deployment_name(t),
                "fault_type": fault_type,
                "split": splits.get(t.id, "train"),
                "path": t.path,
                "prompt": prompt,
                "answer": answer,
                "tokens": meta["tokens"],
                "devices": list(meta["chosen"]),
                "views": meta["chosen"],
                "roles": {d: t.devices[d]["role"] for d in meta["chosen"]},
                "views_per_device": len(next(iter(meta["chosen"].values()))),
                "view_chars": meta["view_chars"],
                "groups_fitted": groups,
                "decoys_fitted": decoys,
                "first_group_peers": meta["first_group_peers"],
                "evidence_intact": meta["evidence_intact"],
                **checks,
            }
            rows.append(row)
            review[t.id].append(row)
    write_outputs(args.dataset, name, rows)
    print(f"prompts_{name}: {len(rows)} prompts, at most {args.max_tokens} tokens")
    print(
        f"{'task':28s} n  tokens min/max  proof  devices  decoys  guess views/chars/random"
    )
    for tid, lst in review.items():
        tok = [r["tokens"] for r in lst]
        pp = [r["proof_present"] for r in lst if r["proof_present"] is not None]
        ndev = [len(r["devices"]) for r in lst]
        dec = [r["decoys_fitted"] for r in lst]

        def g(key: str, lst=lst) -> float:
            vals = [r[key] for r in lst if r[key] is not None]
            return statistics.fmean(vals) if vals else float("nan")

        print(
            f"{tid:28s} {len(lst)}  {min(tok):6d}/{max(tok):6d}  {sum(pp)}/{len(pp) if pp else '-'}"
            f"  {min(ndev):3d}-{max(ndev):<3d}  {min(dec)}-{max(dec)}"
            f"  {g('most_views_guess_acc'):.2f}/{g('most_chars_guess_acc'):.2f}/{g('random_guess_acc'):.2f}"
        )
    if borrowed:
        print(
            "no fault in the dataset, decoys copy the patterns of all faults: "
            + ", ".join(borrowed)
        )
    # Ten prompts per task are too few to tell a leak from chance, so the check
    # draws more selections (without rendering them); the prompts' own shares
    # are shown alongside.
    draws = []
    for t in tasks:
        for i in range(BALANCE_DRAWS):
            rng = random.Random(f"balance:{args.seed}:{t.id}:{i}")
            sel = select(t, evidence[t.id], patterns[deployment(t)], rng)
            draws.append(
                {
                    "deployment": deployment_name(t),
                    "fault_type": "healthy" if not evidence[t.id] else "fault",
                    "views": sel.views,
                    "roles": {d: t.devices[d]["role"] for d in sel.views},
                }
            )
    shown = {(dep, item): (f, h) for dep, item, f, h, _ in balance(rows)}
    print(
        f"fault vs healthy share per deployment, {BALANCE_DRAWS} selections per task "
        f"(flagged from {BALANCE_GAP}) and the written prompts:"
    )
    seen: dict[str, int] = collections.Counter()
    flagged = 0
    for dep, item, f, h, gap in balance(draws):
        seen[dep] += 1
        if seen[dep] <= 2 or gap >= BALANCE_GAP:
            flag = "  FLAG" if gap >= BALANCE_GAP else ""
            flagged += gap >= BALANCE_GAP
            pf, ph = shown.get((dep, item), (float("nan"), float("nan")))
            print(
                f"  {dep:34s} {item:24s} {f:.2f} vs {h:.2f}   prompts {pf:.2f} vs {ph:.2f}{flag}"
            )
    print(f"{flagged} view kinds or roles flagged")
    for tid, counts in warnings.items():
        print(
            f"WARNING {tid}: "
            + "; ".join(
                f"{what} in {n}/{args.samples} prompts" for what, n in counts.items()
            )
        )
    if any("only 0 decoy" in what for c in warnings.values() for what in c):
        print(
            "A prompt with a fault and no decoy group shows the evidence as its only "
            "mirrored group, which narrows the fault down to a few devices."
        )


if __name__ == "__main__":
    main()
