"""Text normalization for prompts built from recorded tasks.

Removes run-specific values (timestamps, epochs, IDs, interface indexes,
secrets), replaces opaque tokens with per-prompt pseudonyms, drops fields that
hold a tool's own verdict, and compresses repetitive lines. The rules come from
the earlier agent-trajectory prompt builder.
"""

from __future__ import annotations

import json
import re

_MON = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_DOW = r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)"
TIME_PATTERNS = [
    re.compile(
        r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|\s?[+-]\d{2}:?\d{2}|\s?UTC)?"
    ),
    re.compile(r"\b\d{4}/\d{2}/\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?"),
    re.compile(
        rf"\b(?:{_DOW},?\s+)?\d{{1,2}}\s+{_MON}\s+\d{{4}}\s+\d{{2}}:\d{{2}}:\d{{2}}(?:\s+(?:GMT|UTC|[+-]\d{{4}}))?"
    ),
    re.compile(
        rf"\b(?:{_DOW},?\s+)?{_MON}\s+\d{{1,2}},?\s+(?:\d{{4}}\s+)?\d{{2}}:\d{{2}}:\d{{2}}(?:\.\d+)?(?:\s+(?:UTC|GMT))?(?:\s+\d{{4}})?"
    ),
    re.compile(r"\b\d{4}-\d{2}-\d{2}\b"),
    re.compile(rf"\b{_MON}\s{{1,2}}\d{{1,2}}\s+(?:\d{{2}}:\d{{2}}|\d{{4}})\b"),
    re.compile(r"^\d{2}:\d{2}:\d{2}\.\d{3,9}\b", re.M),
    re.compile(r"(?<![\w:])\d{2}:\d{2}:\d{2}(?:\.\d+)?(?![\w:])"),
]
_NUM = re.compile(r"(?<![\w.])\d{10,19}(?:\.\d+)?(?![\w.])")
_UUID = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I
)
_HEXID = re.compile(r"\b[0-9a-f]{24,}\b", re.I)
_IFLINE = re.compile(r"^(\d+): ([\w.@-]+): <", re.M)
_IFPEER = re.compile(r"@if\d+")
_PRIV = re.compile(
    r"((?:PrivateKey|private[ _]key|password|secret)\s*[=:]\s*)[A-Za-z0-9+/=_-]+", re.I
)
_WG_KEY = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{43}=(?![A-Za-z0-9+/=])")
_MAC = re.compile(r"\b([0-9a-f]{2}:){5}[0-9a-f]{2}\b", re.I)
_COMMENT_RUN = re.compile(r"(?:^[ \t]*(?:#(?!##)|//|;)[^\n]*\n){6,}", re.M)
# Elapsed-time fields that grow with the run, such as OpenFlow durations.
_DURATION = re.compile(r"\bduration=\d+(?:\.\d+)?s")
# Host-level and per-run values: shared host uptime and load, cgroup usage,
# workload seeds, conntrack ids, ephemeral ports.
_UPTIME = re.compile(
    r"up [^,]*(?:days?,\s*)?[\d:]+(?: min)?,\s+\d+ users?,\s+load average: [\d., ]+|up [\d: ]+(?:days?)?[^,]*,\s+load average: [\d., ]+"
)
_CGROUP = re.compile(
    r"\b(usage_usec|user_usec|system_usec|nr_periods|nr_throttled|throttled_usec|nr_bursts|burst_usec)\s+\d+"
)
_SEED = re.compile(r"\b(--seed|seed)[ =]\d+")
_DUID = re.compile(r'((?:server|client)-duid)\s+"[^"]*"')
_CONNTRACK_ID = re.compile(r"\bid=\d+")
_EPHEMERAL = re.compile(r"\b(sport|dport)=(3[2-9]\d{3}|[4-6]\d{4})\b")
# Ages and lifetimes that grow with the run, and generated names.
_AGES = [
    (re.compile(r'"(life|age|uptime|lastUpdate|duration)":\s*\d+'), r'"\1":<age>'),
    (
        re.compile(r'"humanReadableLastUpdate":"[^"]*"'),
        '"humanReadableLastUpdate":"<age>"',
    ),
    (re.compile(r"\b(connected|up) \d+[dhms]\w*|\b\d+[dhms]\w* ago\b"), "<age>"),
]
# Bare ages such as 12m or 9m12s, only in Kubernetes tables (protocol timers
# such as "Hello 10s" stay).
_K8S_ROW = re.compile(
    r"Running|Pending|Completed|CrashLoop|Ready|ClusterIP|LoadBalancer|NodePort|\bNormal\b|\bWarning\b|\bAGE\b|<none>"
)
_BARE_AGE = re.compile(r"(?<![\w.:])\d+[dhms](?:\d+[hms])?(?![\w.:])")
_POD_SUFFIX = re.compile(r"\b([a-z][a-z0-9-]*?)-(?:[0-9a-f]{8,10}-)?[a-z0-9]{5}\b")
_HEX_COOKIE = re.compile(r"\b0x[0-9a-f]{8,}\b", re.I)
_PID = re.compile(r"\bpid=\d+")
_EUI64 = re.compile(
    r"\bfe80::[0-9a-f]{1,4}:[0-9a-f]{1,2}ff:fe[0-9a-f]{2}:[0-9a-f]{1,4}\b", re.I
)
MIN_SECTION_CHARS = 300
# Passwords and keys in router configs (FRR, IOS-style): keep equality only.
_CFG_SECRET = re.compile(
    r"\b((?:password|authentication-key|key-string|md5-key|key)\s+(?:md5\s+|clear\s+|\d\s+)?)(?!<|SECRET_)(\S+)"
)
_LOCAL_PORT = re.compile(r"\b((?:Local|Foreign) port:\s*)\d+")
_WITH_PID = re.compile(r"\bwith pid \d+")
_KEEP_MACS = {"00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"}
# The benchmark's own name, for example in a lab CA's subject.
_BENCHMARK = re.compile(r"\bNIKA\b")
# Lines about NIKA's monitoring plane and the container runtime, which are the
# same on every device of every task.
_PLUMBING = re.compile(
    r"table 4242|\bmgmt\b|172\.28\.\d+\.\d+|/etc/telemetry|prometheus-node-exporter|"
    r"TCP-LISTEN:9100|syslog_forward|"
    # the recorder's own commands, seen by ps
    r"offline-recorder|cut -c1-240|head -80|runc:|\bsleep 1$|ss -lntup|ps -eo |"
    r"ss -tan|awk 'NR>1|sysctl net\.ipv4\.ip_forward|\[tc\]$|nstat -asz|"
    r"for d in \$\(ls /sys/class/net\)|echo '###"
)

# JSON fields that hold a tool's own judgement rather than an observation.
VERDICT_KEYS = {
    "anomalies",
    "anomaly_count",
    "mismatches",
    "missing_tables",
    "matches_intent",
    "verdict",
    "diagnosis",
    "is_anomaly",
    "healthy",
    "severity",
    "anomalous_pairs",
    "high_latency_pairs",
    "unreachable_pairs",
    "pipeline_matches_intent",
    "onos_oob",
    "fabric_mgr_oob",
}


_STANZA = re.compile(r"^(?:\d+|N): [\w.@-]+: <")


def _drop_plumbing(text: str) -> str:
    """Drop monitoring-plane lines; for ``ip`` link listings, drop whole interfaces."""
    out: list[str] = []
    skipping = False
    for line in text.split("\n"):
        if _STANZA.match(line):
            skipping = bool(_PLUMBING.search(line))
            if skipping:
                continue
        elif skipping and line.startswith((" ", "\t")):
            continue
        else:
            skipping = False
        if not _PLUMBING.search(line):
            out.append(line)
    return "\n".join(out)


def _epoch_ok(value: float, window: tuple[float, float]) -> bool:
    lo, hi = window
    return any(lo <= value / scale <= hi for scale in (1, 1e3, 1e6, 1e9))


def strip_verdicts(value):
    """Remove verdict fields from parsed JSON, recursively."""
    if isinstance(value, dict):
        return {k: strip_verdicts(v) for k, v in value.items() if k not in VERDICT_KEYS}
    if isinstance(value, list):
        return [strip_verdicts(v) for v in value]
    return value


def compact_json(text: str) -> str | None:
    """Verdict-free, one-object-per-line rendering of a JSON document."""
    s = text.strip()
    if not s or s[0] not in "{[":
        return None
    try:
        value = strip_verdicts(json.loads(s))
    except ValueError:
        return None
    lines: list[str] = []

    def walk(v, prefix: str) -> None:
        if isinstance(v, dict) and any(isinstance(x, (dict, list)) for x in v.values()):
            for k, x in v.items():
                walk(x, f"{prefix}{k}.")
        elif isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
            lines.append(f"### {prefix.rstrip('.')}")
            lines.extend(json.dumps(x, separators=(",", ":")) for x in v)
            lines.append("")
        else:
            lines.append(
                f"{prefix.rstrip('.')}: {json.dumps(v, separators=(',', ':'))}"
            )

    walk(value, "")
    return "\n".join(lines)


def normalize(text: str, window: tuple[float, float]) -> str:
    """Mask run-specific values and drop monitoring-plane lines."""
    text = _drop_plumbing(text)
    for pattern in TIME_PATTERNS:
        text = pattern.sub("<time>", text)
    text = _NUM.sub(
        lambda m: "<time>" if _epoch_ok(float(m.group()), window) else m.group(), text
    )
    text = _UUID.sub("<id>", text)
    text = _HEXID.sub("<id>", text)
    text = _IFLINE.sub(
        lambda m: m.group(0) if m.group(1) == "1" else f"N: {m.group(2)}: <", text
    )
    text = _IFPEER.sub("@ifN", text)
    text = _PRIV.sub(r"\1<secret>", text)
    text = _DURATION.sub("duration=<elapsed>", text)
    text = _BENCHMARK.sub("Lab", text)
    text = _UPTIME.sub("up <uptime>, load average: <load>", text)
    text = _CGROUP.sub(r"\1 <n>", text)
    text = _SEED.sub(r"\1 <n>", text)
    text = _DUID.sub(r'\1 "<duid>"', text)
    text = _CONNTRACK_ID.sub("id=<n>", text)
    text = _EPHEMERAL.sub(r"\1=<ephemeral>", text)
    text = _ps_columns(text)
    for pattern, repl in _AGES:
        text = pattern.sub(repl, text)
    text = "\n".join(
        _BARE_AGE.sub("<age>", ln) if _K8S_ROW.search(ln) else ln
        for ln in text.split("\n")
    )
    text = _POD_SUFFIX.sub(
        lambda m: (
            m.group(1) + "-<hash>"
            if re.search(r"\d", m.group(0).rsplit("-", 1)[1])
            else m.group(0)
        ),
        text,
    )
    text = _HEX_COOKIE.sub("0x<id>", text)
    text = _PID.sub("pid=<n>", text)
    text = _WITH_PID.sub("with pid <n>", text)
    text = _LOCAL_PORT.sub(r"\1<port>", text)
    text = _EUI64.sub("fe80::<eui64>", text)
    text = "\n".join(ln.rstrip() for ln in text.split("\n"))
    text = _COMMENT_RUN.sub(
        lambda m: f"[{m.group(0).count(chr(10))} comment lines]\n", text
    )
    return text


class Pseudonyms:
    """Per-prompt consistent pseudonyms for opaque tokens; equality is kept."""

    def __init__(self) -> None:
        self.maps: dict[str, dict[str, str]] = {"KEY": {}, "MAC": {}, "SECRET": {}}

    def _name(self, kind: str, value: str) -> str:
        table = self.maps[kind]
        return table.setdefault(value, f"{kind}_{len(table) + 1}")

    def apply(self, text: str) -> str:
        text = _WG_KEY.sub(lambda m: self._name("KEY", m.group()), text)
        text = _CFG_SECRET.sub(
            lambda m: m.group(1) + self._name("SECRET", m.group(2)), text
        )
        return _MAC.sub(
            lambda m: (
                m.group().lower()
                if m.group().lower() in _KEEP_MACS
                else self._name("MAC", m.group().lower())
            ),
            text,
        )


_PS_HEADER = re.compile(r"^\s*PID\s+PPID\s+STAT\s+%CPU\s+%MEM\s+ELAPSED\s+COMMAND\s*$")
_PS_ROW = re.compile(r"^\s*\d+\s+\d+\s+(\S+\s+[\d.]+\s+[\d.]+)\s+\S+\s+(.*)$")


def _ps_columns(text: str) -> str:
    """Drop PID, PPID and ELAPSED from ``ps`` tables; they differ per run."""
    lines, in_ps = [], False
    for line in text.split("\n"):
        if _PS_HEADER.match(line):
            in_ps = True
            lines.append("STAT %CPU %MEM COMMAND")
            continue
        m = _PS_ROW.match(line) if in_ps else None
        if m:
            lines.append(f"{m.group(1)} {m.group(2)}")
        else:
            in_ps = in_ps and bool(line.strip())
            lines.append(line)
    return "\n".join(lines)


def collapse_duplicates(text: str) -> str:
    """Replace runs of identical lines with one line and a count."""
    out, prev, n = [], None, 0
    for line in text.split("\n") + [None]:
        if line == prev:
            n += 1
            continue
        if prev is not None:
            out.append(prev if n == 1 else f"{prev}   (x{n})")
        prev, n = line, 1
    return "\n".join(out)


def cap(text: str, max_chars: int) -> str:
    """Fit ``text`` into ``max_chars``, sharing the room fairly between sections.

    Sections shorter than an equal share stay whole; the remaining room is
    split evenly between the longer ones, which keep their start. When there
    are too many sections for each to keep a useful start, later sections are
    dropped whole.
    """
    if len(text) <= max_chars:
        return text
    sections = re.split(r"(?=^### )", text, flags=re.M)
    dropped = 0
    while len(sections) > 1 and len(sections) * MIN_SECTION_CHARS > max_chars:
        sections.pop()
        dropped += 1
    room = max_chars
    open_ = sorted(range(len(sections)), key=lambda i: len(sections[i]))
    share = {}
    while open_:
        fair = room // len(open_)
        i = open_[0]
        if len(sections[i]) <= fair:
            share[i] = len(sections[i])
            room -= share[i]
            open_.pop(0)
        else:
            for j in open_:
                share[j] = fair
            break
    kept = []
    for i, sec in enumerate(sections):
        limit = share[i]
        if len(sec) > limit:
            cut = sec.rfind("\n", 0, limit)
            sec = (
                sec[: cut if cut > 0 else limit]
                + f"\n  [... {len(sec) - limit} characters omitted]\n"
            )
        kept.append(sec)
    if dropped:
        kept.append(f"\n  [... {dropped} more sections omitted]\n")
    return "".join(kept)
