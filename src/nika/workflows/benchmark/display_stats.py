"""Running scores and usage counters for the benchmark dashboard."""

import sys
from dataclasses import dataclass
from typing import Any, TypeGuard

from nika.workflows.leaderboard.schema import PRIMARY_METRIC


def _display_number(value: object) -> TypeGuard[int | float]:
    # Compare before any float conversion. JSON integers may exceed the float range.
    return (type(value) is int or type(value) is float) and abs(
        value
    ) <= sys.float_info.max


@dataclass
class _Counts:
    """Keep constant-size summaries for counters reported by each trial."""

    count: int = 0
    total: int = 0
    minimum: int = 0
    maximum: int = 0

    def add(self, value: int) -> None:
        self.minimum = min(self.minimum, value) if self.count else value
        self.maximum = max(self.maximum, value)
        self.total += value
        self.count += 1


# Score labels on a single trial and on the running average, respectively.
_SCORE_LABELS = {
    PRIMARY_METRIC: ("rca", PRIMARY_METRIC),
    "localization_f1": ("loc", "loc_f1"),
    "detection_score": ("det", "det"),
}


class RollingStats:
    def __init__(self, primary_metric: str = PRIMARY_METRIC):
        self.labels = (
            _SCORE_LABELS
            if primary_metric == PRIMARY_METRIC
            else {primary_metric: (primary_metric, primary_metric)}
        )
        self.scores: dict[str, list[float]] = {key: [] for key in self.labels}
        counters = ("in_tokens", "out_tokens", "steps", "tool_calls")
        self.usage = {key: _Counts() for key in counters}
        self.successes = self.failures = 0

    def observe(self, metrics: dict[str, Any] | None, *, failed: bool) -> str:
        if failed:
            self.failures += 1
        else:
            self.successes += 1
        if not metrics:
            return ""
        bits = []
        for name, bucket in self.scores.items():
            value = metrics.get(name)
            if _display_number(value):
                bucket.append(float(value))
                bits.append(f"{self.labels[name][0]}={value:.3f}")
        for key, counter in self.usage.items():
            value = metrics.get(key)
            if _display_number(value) and value >= 0:
                counter.add(int(value))
        return ("  " + " ".join(bits)) if bits else ""

    def score_line(self) -> str:
        averages = []
        for name, values in self.scores.items():
            mean = f"{sum(values) / len(values):.3f}" if values else "—"
            averages.append(f"{self.labels[name][1]}={mean}")
        return f"avg {'  '.join(averages)}  ok={self.successes}  fail={self.failures}"

    def throughput_line(self, *, completed: int, elapsed_s: float) -> str:
        parts: list[str] = []
        if elapsed_s > 0 and completed > 0:
            parts.append(f"{completed / elapsed_s:.2f} trials/s")
        steps, tools = self.usage["steps"], self.usage["tool_calls"]
        if elapsed_s > 0 and steps.count and _display_number(steps.total):
            parts.append(f"{steps.total / elapsed_s:.2f} req/s")
        if tools.count:
            parts.append(f"avg tools={tools.total / tools.count:.1f}")
        return "  ".join(parts) or "—"

    def token_line(self) -> str:
        parts = []
        for label, key in (("in_tok", "in_tokens"), ("out_tok", "out_tokens")):
            bucket = self.usage[key]
            if bucket.count:
                parts.append(
                    f"{label} min/avg/max={bucket.minimum}/{bucket.total / bucket.count:.0f}/{bucket.maximum}"
                )
        return "  ".join(parts) or "—"
