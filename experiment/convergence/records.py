"""Locate completed measurements without treating capture gaps as runtime failure."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path


def completed_record(run: Path) -> Path | None:
    """Require an explicit, hash-bound decision for a partial state export."""
    meta, error = run / "meta.json", run / "error.json"
    if meta.is_file() and not error.exists():
        return meta
    acceptance = run / "timing-resource-acceptance.json"
    if not error.is_file() or not acceptance.is_file():
        return None
    decision = json.loads(acceptance.read_text())
    if not all(
        decision.get(key) is True
        for key in ("timing_valid", "resources_valid", "cleanup_verified")
    ):
        return None
    if decision.get("error_scope") != "state_export":
        raise ValueError(f"Unsupported acceptance scope: {acceptance}")
    if decision["error_sha256"] != hashlib.sha256(error.read_bytes()).hexdigest():
        raise ValueError(f"Accepted error record changed: {error}")
    return error
