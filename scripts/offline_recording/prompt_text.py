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
    re.compile(r"\b\d{2}:\d{2}:\d{2}(?:\.\d+)?\b"),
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
# Lines about NIKA's monitoring plane and the container runtime, which are the
# same on every device of every task.
_PLUMBING = re.compile(
    r"table 4242|\bmgmt\b|172\.28\.\d+\.\d+|/etc/telemetry|prometheus-node-exporter|"
    r"TCP-LISTEN:9100|syslog_forward|127\.0\.0\.11|DOCKER_OUTPUT|DOCKER_POSTROUTING"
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
    "status",
    "summary",
    "onos_oob",
    "fabric_mgr_oob",
}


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
            lines.append(f"{prefix.rstrip('.')}:")
            lines.extend(json.dumps(x, separators=(",", ":")) for x in v)
        else:
            lines.append(
                f"{prefix.rstrip('.')}: {json.dumps(v, separators=(',', ':'))}"
            )

    walk(value, "")
    return "\n".join(lines)


def normalize(text: str, window: tuple[float, float]) -> str:
    """Mask run-specific values and drop monitoring-plane lines."""
    text = "\n".join(ln for ln in text.split("\n") if not _PLUMBING.search(ln))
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
    text = _COMMENT_RUN.sub(
        lambda m: f"[{m.group(0).count(chr(10))} comment lines]\n", text
    )
    return text


class Pseudonyms:
    """Per-prompt consistent pseudonyms for opaque tokens; equality is kept."""

    def __init__(self) -> None:
        self.maps: dict[str, dict[str, str]] = {"KEY": {}, "MAC": {}}

    def _name(self, kind: str, value: str) -> str:
        table = self.maps[kind]
        return table.setdefault(value, f"{kind}_{len(table) + 1}")

    def apply(self, text: str) -> str:
        text = _WG_KEY.sub(lambda m: self._name("KEY", m.group()), text)
        return _MAC.sub(lambda m: self._name("MAC", m.group().lower()), text)


_TEMPLATE = re.compile(
    r"\d+(?:\.\d+)*(?:/\d+)?|[0-9a-f]{2}(?::[0-9a-f]{2})+|\b[0-9a-f]{6,}\b", re.I
)


def collapse_similar(text: str, keep: int = 2) -> str:
    """Within each section, keep the first ``keep`` lines of each shape.

    Lines that differ only in numbers, addresses or IDs share a shape; later
    ones are replaced by one count line, so long tables keep their variety.
    """
    out: list[str] = []
    seen: dict[str, int] = {}
    dropped: dict[str, int] = {}
    order: list[str] = []

    def flush() -> None:
        for shape in order:
            if dropped.get(shape):
                out.append(f"  [... {dropped[shape]} more lines like the above]")
        seen.clear()
        dropped.clear()
        order.clear()

    for line in text.split("\n"):
        if line.startswith("### ") or not line.strip():
            flush()
            out.append(line)
            continue
        shape = _TEMPLATE.sub("#", line)
        n = seen.get(shape, 0)
        if n < keep:
            out.append(line)
            seen[shape] = n + 1
            if n == 0:
                order.append(shape)
        else:
            dropped[shape] = dropped.get(shape, 0) + 1
    flush()
    return "\n".join(out)


def cap(text: str, max_chars: int) -> str:
    """Fit ``text`` into ``max_chars``, sharing the room fairly between sections.

    Sections shorter than an equal share stay whole; the remaining room is
    split evenly between the longer ones, which keep their start.
    """
    if len(text) <= max_chars:
        return text
    sections = re.split(r"(?=^### )", text, flags=re.M)
    room, open_ = (
        max_chars,
        sorted(range(len(sections)), key=lambda i: len(sections[i])),
    )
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
                share[j] = max(120, fair)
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
    return "".join(kept)
