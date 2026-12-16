"""Shared CLI utilities."""

from datetime import UTC, datetime

import typer

from nika.utils.session_resolve import resolve_running_session_id, resolve_session_id


def parse_set_options(raw_items: list[str] | None) -> dict[str, str]:
    overrides: dict[str, str] = {}
    for raw in raw_items or []:
        if "=" not in raw:
            raise typer.BadParameter(f"Invalid --set value {raw!r}. Use key=value.")
        key, value = raw.split("=", 1)
        key = key.strip()
        if not key:
            raise typer.BadParameter(
                f"Invalid --set value {raw!r}. Key cannot be empty."
            )
        overrides[key] = value.strip()
    return overrides


def env_id_from_lab(lab_name: str | None) -> str:
    """Derive a short display ENV ID from a lab instance name.

    Lab names follow ``{scenario}__{tag}`` where ``tag`` ends with a
    6-character suffix shared with the session id.
    """
    if not lab_name:
        return "—"
    parts = lab_name.rsplit("__", 1)
    if len(parts) == 2:
        scenario, tag = parts
        suffix = tag.rsplit("-", 1)[-1][:6]
        return f"{scenario}_{suffix}"
    return lab_name[:12]


def human_age(iso_str: str | None) -> str:
    """Return a compact human-readable duration since *iso_str*."""
    if not iso_str:
        return "—"
    try:
        then = datetime.fromisoformat(iso_str)
        if then.tzinfo is None:
            then = then.replace(tzinfo=UTC)
        total = int((datetime.now(UTC) - then).total_seconds())
        if total < 60:
            return f"{total}s"
        if total < 3600:
            return f"{total // 60}m"
        if total < 86400:
            h, rem = divmod(total, 3600)
            return f"{h}h{rem // 60}m"
        d, rem = divmod(total, 86400)
        return f"{d}d{rem // 3600}h"
    except (TypeError, ValueError, OverflowError):
        return "—"


def fmt_table(headers: list[str], rows: list[list[str]]) -> str:
    """Return an aligned ASCII table string (no borders)."""
    if not rows:
        widths = [len(h) for h in headers]
    else:
        widths = [
            max(len(h), max(len(r[i]) for r in rows)) for i, h in enumerate(headers)
        ]
    sep = "  ".join("-" * w for w in widths)
    header_line = "  ".join(h.ljust(w) for h, w in zip(headers, widths, strict=True))
    data_lines = [
        "  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)) for row in rows
    ]
    return "\n".join([header_line, sep] + data_lines)


def require_session_id(session_id: str | None = None) -> str:
    """Resolve a runtime session id or raise ``typer.BadParameter``."""
    try:
        return resolve_session_id(session_id)
    except (FileNotFoundError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc


def require_running_session_id(session_id: str | None = None) -> str:
    """Resolve a running session id or raise ``typer.BadParameter``."""
    try:
        return resolve_running_session_id(session_id)
    except (FileNotFoundError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
