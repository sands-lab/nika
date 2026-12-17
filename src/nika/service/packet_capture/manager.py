"""Session-scoped packet capture lifecycle management."""

from __future__ import annotations

import shlex
import uuid
from datetime import UTC, datetime

from nika.runtime.base import LabRuntime
from nika.service.packet_capture.artifact import read_meta, write_meta
from nika.service.packet_capture.capture_backend import (
    discard_capture,
    remote_paths,
    start_capture,
    stop_capture,
)
from nika.service.packet_capture.inspect import inspect_capture, tshark_version
from nika.service.packet_capture.limits import clamp_start_limits
from nika.service.packet_capture.models import CaptureMeta


class CaptureManager:
    """Manage concurrent packet captures for one troubleshooting session.

    Capture files and metadata stay on lab nodes; nothing is written under the
    session/result directory.
    """

    def __init__(self, *, runtime: LabRuntime) -> None:
        self.runtime = runtime

    def start(
        self,
        *,
        device: str,
        interface: str,
        capture_filter: str | None = None,
        max_duration_sec: float | None = None,
        max_packets: int | None = None,
        max_bytes: int | None = None,
    ) -> dict:
        limits = clamp_start_limits(
            max_duration_sec=max_duration_sec,
            max_packets=max_packets,
            max_bytes=max_bytes,
        )
        capture_id = uuid.uuid4().hex
        meta = start_capture(
            self.runtime,
            capture_id=capture_id,
            device=device,
            interface=interface,
            capture_filter=capture_filter,
            limits=limits,
        )
        try:
            write_meta(self.runtime, device, meta.to_dict())
        except BaseException as error:
            discard_capture(self.runtime, device, capture_id, error)
            raise
        return {
            "capture_id": capture_id,
            "status": "running",
            "started_at": meta.started_at,
            "limits_applied": limits.to_dict(),
        }

    def stop(self, capture_id: str) -> dict:
        meta = CaptureMeta.from_dict(read_meta(self.runtime, capture_id))
        remote_path, pid_path = remote_paths(capture_id)
        meta.remote_path = remote_path
        meta.pid_path = pid_path
        if meta.status == "failed":
            raise RuntimeError(f"Capture {capture_id!r} failed to produce an artifact")
        if meta.status == "stopped":
            return self._stop_payload(meta)

        try:
            stats = stop_capture(
                self.runtime,
                device=meta.device,
                pid_path=pid_path,
                remote_path=remote_path,
                capture_backend=meta.capture_backend,
            )
        except FileNotFoundError:
            meta.status = "failed"
            write_meta(self.runtime, meta.device, meta.to_dict())
            raise
        stopped_at = datetime.now(UTC).isoformat()
        meta.status = "stopped"
        meta.stopped_at = stopped_at
        meta.packet_count = stats.packet_count
        meta.captured_bytes = stats.captured_bytes
        meta.dropped_packets = stats.dropped_packets
        meta.dumpcap_version = stats.dumpcap_version
        try:
            meta.tshark_version = tshark_version(self.runtime, meta.device)
        except (OSError, RuntimeError):
            meta.tshark_version = None
        write_meta(self.runtime, meta.device, meta.to_dict())
        return self._stop_payload(meta)

    def inspect(
        self,
        capture_id: str,
        *,
        view: str,
        display_filter: str | None = None,
        protocol: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict:
        meta = CaptureMeta.from_dict(read_meta(self.runtime, capture_id))
        remote_path, pid_path = remote_paths(capture_id)
        meta.remote_path = remote_path
        meta.pid_path = pid_path
        if meta.status == "failed":
            raise RuntimeError(f"Capture {capture_id!r} failed; start a new capture")
        if meta.status != "stopped":
            raise RuntimeError(
                f"Capture {capture_id!r} is not stopped yet; call packet_capture_stop first"
            )
        quoted_remote = shlex.quote(remote_path)
        exists = self.runtime.exec(
            meta.device,
            f"test -f {quoted_remote} && echo yes || echo no",
            timeout=5,
        ).strip()
        if exists != "yes":
            raise FileNotFoundError(
                f"Capture file missing on {meta.device!r}: {remote_path}"
            )

        if display_filter and display_filter not in meta.inspect_display_filters:
            meta.inspect_display_filters.append(display_filter)
            write_meta(self.runtime, meta.device, meta.to_dict())

        payload = inspect_capture(
            self.runtime,
            meta.device,
            remote_path,
            view=view,
            display_filter=display_filter,
            protocol=protocol,
            limit=limit,
            offset=offset,
        )
        payload["capture_id"] = capture_id
        return payload

    @staticmethod
    def _stop_payload(meta: CaptureMeta) -> dict:
        duration_sec = 0.0
        if meta.started_at and meta.stopped_at:
            start = datetime.fromisoformat(meta.started_at)
            stop = datetime.fromisoformat(meta.stopped_at)
            duration_sec = max(0.0, (stop - start).total_seconds())
        artifact_info = {
            "device": meta.device,
            "remote_path": meta.remote_path,
            "dumpcap_version": meta.dumpcap_version,
            "tshark_version": meta.tshark_version,
        }
        return {
            "capture_id": meta.capture_id,
            "packet_count": meta.packet_count or 0,
            "captured_bytes": meta.captured_bytes or 0,
            "duration_sec": duration_sec,
            "dropped_packets": meta.dropped_packets or 0,
            "artifact": artifact_info,
        }
