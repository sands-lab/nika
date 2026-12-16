"""Host-side JSONL trace writer for ``{trace_dir}/messages.jsonl``.

Rows use the trace format of the runtime contract
(``{timestamp, phase, event, **payload}``), so inspect and the trace parser
read host and agent rows alike.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent.runtime.contract import MESSAGES_FILENAME


class TraceLogger:
    """Appends host events of one phase to ``{trace_dir}/messages.jsonl``.

    With *echo*, each row's ``message`` field is also printed to stderr.
    """

    def __init__(self, phase: str, trace_dir: str, *, echo: bool = False) -> None:
        self.phase = phase
        self.echo = echo
        self._path = Path(trace_dir) / MESSAGES_FILENAME
        os.makedirs(trace_dir, exist_ok=True)

    def log(self, event: str, payload: dict[str, Any]) -> None:
        entry = {
            "timestamp": datetime.now(UTC).isoformat(),
            "phase": self.phase,
            "event": event,
            **payload,
        }
        # JSON can carry lone surrogates from a model only as escape sequences.
        with self._path.open("a", encoding="utf-8", errors="backslashreplace") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        if self.echo and payload.get("message"):
            message = str(payload["message"]).encode("utf-8", "backslashreplace")
            print(message.decode("utf-8"), file=sys.stderr, flush=True)

    def log_agent_start(self, **fields: Any) -> None:
        """Phase bookend: phase work is beginning."""
        self.log("agent_start", fields)

    def log_agent_done(self, **fields: Any) -> None:
        """Phase bookend: phase work finished successfully."""
        self.log("agent_done", fields)

    def log_agent_error(self, error: Any, **fields: Any) -> None:
        """Phase bookend: phase work failed."""
        self.log("agent_error", {"error": str(error), **fields})
