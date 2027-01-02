"""Packet capture metadata stored on lab nodes (never under session/result dirs)."""

from __future__ import annotations

import json
import re
import shlex

from nika.runtime.base import LabRuntime

_CAPTURE_ID_RE = re.compile(r"[0-9a-f]{32}")


def validate_capture_id(capture_id: str) -> str:
    """Ensure *capture_id* is a canonical 32-character lowercase hex identifier."""
    if not isinstance(capture_id, str) or not _CAPTURE_ID_RE.fullmatch(capture_id):
        raise ValueError(
            f"Invalid capture_id {capture_id!r}; expected 32 lowercase hex characters"
        )
    return capture_id


def remote_meta_path(capture_id: str) -> str:
    return f"/tmp/capture-{validate_capture_id(capture_id)}.meta.json"


def write_meta(runtime: LabRuntime, device: str, meta: dict) -> None:
    path = remote_meta_path(str(meta["capture_id"]))
    content = json.dumps(meta, indent=2, sort_keys=True) + "\n"
    error = runtime.write_file(device, path, content)
    if error and error.strip():
        raise RuntimeError(
            f"Could not write capture metadata on {device}: {error.strip()}"
        )


def read_meta(
    runtime: LabRuntime,
    capture_id: str,
    *,
    device: str | None = None,
) -> dict:
    path = remote_meta_path(capture_id)
    quoted = shlex.quote(path)
    nodes = [device] if device else runtime.list_nodes()
    for node in nodes:
        exists = runtime.exec(
            node,
            f"test -f {quoted} && echo yes || echo no",
            timeout=5,
        ).strip()
        if exists != "yes":
            continue
        raw = runtime.exec(node, f"cat {quoted}", timeout=10)
        meta = json.loads(raw)
        if (
            not isinstance(meta, dict)
            or meta.get("capture_id") != capture_id
            or meta.get("device") != node
        ):
            raise ValueError(
                f"Capture metadata on {node!r} does not match capture {capture_id!r}"
            )
        return meta
    raise FileNotFoundError(f"Capture {capture_id!r} not found on lab nodes")
