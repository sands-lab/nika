"""Record only the advertised reset time when a subscription defers a request."""

import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4


def maybe_defer(system, message):
    match = re.search(
        r"resets?\s+(\d{1,2})(?::(\d\d))?\s*([ap]m)\s*\(UTC\)", message, re.I
    )
    if "RQ1_QUOTA_DIR" not in os.environ:
        return None
    now = datetime.now(UTC)
    if match:
        hour, minute, meridiem = match.groups()
        target = now.replace(
            hour=int(hour) % 12 + 12 * (meridiem.lower() == "pm"),
            minute=int(minute or 0),
            second=5,
            microsecond=0,
        )
        if target <= now:
            target += timedelta(days=1)
    else:
        target = now + timedelta(minutes=15)
    directory = Path(os.environ["RQ1_QUOTA_DIR"])
    current = directory / f"{system}.json"
    if current.exists():
        existing = json.loads(current.read_text())
        recent = datetime.fromisoformat(existing["reset_at_utc"])
        if recent > target:
            return f"{system} subscription quota defers this round until {recent.isoformat()}"
    temporary = current.with_name(f".{current.name}.{uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(
            {
                "at_utc": now.isoformat(),
                "reset_at_utc": target.isoformat(),
                "reason": "subscription rate limit"
                if match
                else "subscription rate limit with no UTC reset reported",
            },
            indent=2,
        )
        + "\n"
    )
    temporary.replace(current)
    return f"{system} subscription quota defers this round until {target.isoformat()}"
