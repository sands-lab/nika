"""Canonical task identity, selectors and catalog views, independent of a run."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote

from nika.incident import row_failures
from nika.net_env.isp.identity import ISP_DEPLOY_KEYS
from nika.traffic.profiles import TrafficProfile, normalize_traffic

__all__ = [
    "benchmark_option_id",
    "benchmark_row_fingerprint",
    "describe_task_payload",
    "index_rows_by_task_id",
    "parse_task_selector",
    "sanitize_token",
    "task_catalog_entry",
    "task_grid_sha256",
    "task_id_for_row",
    "task_id_matches_pair",
    "task_label",
]

_SAFE_TOKEN_RE = re.compile(r"[^a-zA-Z0-9._-]+")

# Preferred order and abbreviations for the trial label.
_INJECT_LABELS = {
    "host_name": "host",
    "host_name_2": "host2",
    "intf_name": "intf",
    "router_name": "router",
    "src": "src",
    "dst": "dst",
    "node": "node",
    "vip": "vip",
}

_HASH_PREFIX_LENGTH = 28
_TRIAL_SUFFIX_RE = re.compile(r"^(.*)__t(\d+)$")
# rpki is a flag handled separately by case keys and catalog entries.
_CATALOG_DEPLOY_KEYS = (
    "topo_size",
    *(key for key in ISP_DEPLOY_KEYS if key != "rpki"),
)


def _fingerprint_inject(row: dict[str, Any], failures: list[str]) -> dict[str, Any]:
    inject = row.get("inject") or {}
    if len(failures) > 1:
        nested: dict[str, dict[str, str]] = {}
        for failure in failures:
            piece = inject.get(failure) if isinstance(inject, dict) else {}
            if isinstance(piece, dict):
                nested[failure] = {str(k): str(v) for k, v in sorted(piece.items())}
        return nested
    return {
        str(k): str(v) for k, v in sorted(inject.items()) if not isinstance(v, dict)
    }


def _identity(row: dict[str, Any]) -> tuple[dict[str, Any], TrafficProfile | None]:
    """Stable identity fields for one catalog/case row (names + deploy params)."""
    failures = row_failures(row)
    profile = normalize_traffic(row.get("traffic"))
    identity = {
        "scenario": row["scenario"],
        "problem": row["failure"],
        "problems": failures,
        "topo_size": row.get("topo_size") or "",
        **{
            key: bool(row.get(key, False)) if key == "rpki" else row.get(key) or ""
            for key in ISP_DEPLOY_KEYS
        },
        # Only when set, so rows without telemetry keep their published identity.
        **({"telemetry": list(row["telemetry"])} if row.get("telemetry") else {}),
        **({"traffic": profile.case_value()} if profile else {}),
        "inject": _fingerprint_inject(row, failures),
    }
    if row.get("schedule") is not None:
        identity["schedule"] = _schedule_identity(row["schedule"])
    return identity, profile


def _schedule_identity(value: Any) -> dict[str, Any]:
    from nika.schedule import Schedule

    return Schedule.model_validate(value).model_dump(
        mode="json",
        by_alias=True,
        exclude_none=True,
        exclude_defaults=True,
        exclude={"events": {"__all__": {"root_causes"}}},
    )


def _canonical(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def task_grid_sha256(rows: list[dict[str, Any]]) -> str:
    """Include expected answers omitted from the public task IDs."""
    return hashlib.sha256(_canonical({"tasks": rows}).encode()).hexdigest()


def benchmark_row_fingerprint(row: dict[str, Any]) -> str:
    """Canonical identity string for equality and Dev/Test isolation checks."""
    identity, _ = _identity(row)
    return _canonical(identity)


def benchmark_option_id(row: dict[str, Any]) -> str:
    """Return a readable, stable identity for one catalog option."""
    identity: list[tuple[str, Any]] = [
        ("scenario", row["scenario"]),
        ("topo_size", row.get("topo_size") or ""),
    ]
    identity.extend((key, row[key]) for key in ISP_DEPLOY_KEYS if key in row)
    if row.get("telemetry"):
        identity.append(("telemetry", ",".join(row["telemetry"])))
    profile = normalize_traffic(row.get("traffic"))
    if profile:
        identity.append(("traffic", profile.label()))
    identity.append(("problem", row["failure"]))
    if row.get("schedule") is not None:
        identity.append(("schedule", _canonical(_schedule_identity(row["schedule"]))))
    identity.extend(
        (f"inject.{key}", value)
        for key, value in sorted((row.get("inject") or {}).items())
    )

    def component(key: str, value: Any) -> str:
        if value in (None, ""):
            text = "-"
        elif isinstance(value, bool):
            text = str(value).lower()
        else:
            text = str(value)
        return f"{quote(key, safe='-._~')}={quote(text, safe='-._~')}"

    return "__".join(component(key, value) for key, value in identity)


def sanitize_token(value: str) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", value.strip())
    return cleaned.strip("._-") or "case"


def task_label(row: dict[str, Any]) -> str:
    """Human-facing task label: scenario/failure, size, inject."""
    scenario = str(row.get("scenario") or "?")
    failure = str(row.get("failure") or "?")
    bits = [f"{scenario}/{failure}"]
    topo = row.get("topo_size") or row.get("topo") or ""
    if topo != "":
        bits.append(str(topo))
    inject = row.get("inject")
    if isinstance(inject, dict):
        for key in (*_INJECT_LABELS, *sorted(inject.keys() - _INJECT_LABELS.keys())):
            value = inject.get(key)
            if value not in (None, "") and not isinstance(value, dict):
                bits.append(f"{_INJECT_LABELS.get(key, key)}={value}")
    if row.get("schedule") is not None:
        bits.append(f"schedule={task_id_for_row(row).rsplit('__h', 1)[-1]}")
    return " ".join(bits)


def _inject_case_key_parts(inject: Any) -> list[str]:
    if not isinstance(inject, dict):
        return []
    parts: list[str] = []
    for key, value in sorted(inject.items()):
        if isinstance(value, dict):
            for nested_key, nested_value in sorted(value.items()):
                parts.append(sanitize_token(f"{key}-{nested_key}-{nested_value}"))
        else:
            parts.append(sanitize_token(f"{key}-{value}"))
    return parts


def task_id_matches_pair(task_id: str, scenario: str, failure: str) -> bool:
    """Rule out impossible presets without guessing where a hashed name ends."""
    pair = f"{sanitize_token(scenario)}__{sanitize_token(failure)}"
    if task_id == pair or task_id.startswith(pair + "__"):
        return True
    return len(pair) >= _HASH_PREFIX_LENGTH and task_id.startswith(
        pair[:_HASH_PREFIX_LENGTH].rstrip("_-") + "__h"
    )


def task_id_for_row(row: dict[str, Any]) -> str:
    """Stable filesystem-safe case id from scenario / failure / deploy params."""
    identity, profile = _identity(row)
    parts = [
        sanitize_token(str(identity["scenario"])),
        sanitize_token(str(identity["problem"])),
    ]
    for key in _CATALOG_DEPLOY_KEYS:
        value = identity.get(key) or ""
        if value != "":
            parts.append(sanitize_token(str(value)))
    if identity.get("rpki"):
        parts.append("rpki")
    parts.extend(sanitize_token(kind) for kind in identity.get("telemetry", []))
    if profile:
        parts.append(sanitize_token(f"traffic-{profile.label()}"))
    base = "__".join(parts)
    # Reserve five characters for "__tNN". Long and scheduled task IDs
    # hash the full identity, including unsanitized injection parameters.
    if len(base) <= 43 and "schedule" not in identity:
        full = "__".join([base, *_inject_case_key_parts(identity["inject"])])
        if len(full) <= 43:
            return full
    digest = hashlib.sha1(_canonical(identity).encode()).hexdigest()[:12]
    return f"{base[:_HASH_PREFIX_LENGTH].rstrip('_-')}__h{digest}"


def parse_task_selector(selector: str) -> tuple[str, int | None]:
    """Split a public id into ``(task_id, trial_index)``.

    ``trial_index`` is set when *selector* is a trial dirname (``{task_id}__tNN``).
    """
    text = (selector or "").strip()
    if not text:
        raise ValueError("Task id must be a non-empty string.")
    match = _TRIAL_SUFFIX_RE.fullmatch(text)
    if match is None:
        return text, None
    task_id = match.group(1)
    trial_index = int(match.group(2))
    if not task_id or trial_index < 1:
        raise ValueError(f"Invalid trial id {selector!r}")
    return task_id, trial_index


def index_rows_by_task_id(rows: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Map each row's public ``task_id`` to the row. Duplicate ids raise."""
    indexed: dict[str, dict[str, Any]] = {}
    for row in rows:
        task_id = task_id_for_row(row)
        if task_id in indexed:
            raise ValueError(f"Duplicate task_id {task_id!r}")
        indexed[task_id] = row
    return indexed


def task_catalog_entry(
    row: dict[str, Any], *, task_id: str | None = None
) -> dict[str, Any]:
    """Compact operator-facing fields for ``nika benchmark list``."""
    entry: dict[str, Any] = {
        "task_id": task_id or task_id_for_row(row),
        "scenario": row["scenario"],
        "problem": row["failure"],
    }
    for key in _CATALOG_DEPLOY_KEYS:
        value = row.get(key)
        if value not in (None, ""):
            entry[key] = value
    if row.get("rpki"):
        entry["rpki"] = True
    if row.get("telemetry"):
        entry["telemetry"] = list(row["telemetry"])
    if row.get("traffic"):
        entry["traffic"] = dict(row["traffic"])
    if row.get("schedule") is not None:
        from nika.schedule import Schedule

        entry["schedule"] = Schedule.model_validate(row["schedule"]).case_value(
            by_alias=True
        )
    return entry


def describe_task_payload(
    row: dict[str, Any], *, task_id: str | None = None
) -> dict[str, Any]:
    """Decomposed case fields for ``nika benchmark describe``."""
    payload = task_catalog_entry(row, task_id=task_id)
    payload["inject"] = dict(row.get("inject") or {})
    failures = row.get("failures")
    if isinstance(failures, list) and len(failures) > 1:
        payload["problems"] = list(failures)
    if "root_causes" in row:
        payload["root_causes"] = row["root_causes"]
    status = row.get("root_causes_status")
    if status:
        payload["root_causes_status"] = status
    return payload
