import json
import shlex
import time
from datetime import datetime
from typing import Protocol

from nika.net_env.utils.kathara.p4_fabric import INT_REPORTS
from nika.runtime.spec import NodeRole
from nika.service.kathara.base_api import KatharaBaseAPI


def time_bound_seconds(value: str) -> float:
    """Return a time bound of the flow and metric tools as Unix seconds.

    The bound is Unix seconds or nanoseconds, ISO-8601, or ``-N`` for N seconds
    ago.
    """
    return TelemetryAPIMixin._time_bound_ns(value) / 1_000_000_000


class _CheckedHost(Protocol):
    def exec_cmd_checked(
        self, host_name: str, command: str, timeout: float = 10, retries: int = 2
    ) -> str: ...


class TelemetryAPIMixin(_CheckedHost):
    """Query observed INT-MD telemetry from a Kathara collector."""

    @staticmethod
    def _time_bound_ns(value: str) -> int:
        """Normalize Unix seconds or nanoseconds, ISO-8601, or -N seconds ago."""
        if value.startswith("-") and value[1:].replace(".", "", 1).isdigit():
            return time.time_ns() - int(float(value[1:]) * 1_000_000_000)
        if value.isdecimal():
            integer = int(value)
            return integer if integer >= 10**12 else integer * 10**9
        try:
            numeric = float(value)
        except ValueError:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return int(parsed.timestamp() * 1_000_000_000)
        if abs(numeric) < 1_000_000_000_000:
            numeric *= 1_000_000_000
        return int(numeric)

    def int_query_telemetry(
        self,
        start_time: str,
        end_time: str | None = None,
        src: str | None = None,
        dst: str | None = None,
        protocol: str | None = None,
        src_port: int | None = None,
        dst_port: int | None = None,
        flow_id: str | None = None,
        packet_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
        summary: bool = False,
        path_switch_id: int | None = None,
        egress_switch: str | None = None,
    ) -> list[dict]:
        """Query observed INT-MD traces from the scenario collector."""
        start_ns = self._time_bound_ns(start_time)
        end_ns = self._time_bound_ns(end_time) if end_time is not None else None
        if offset < 0:
            raise ValueError("offset must be nonnegative")
        filters = {
            k: v
            for k, v in dict(
                src=src,
                dst=dst,
                protocol=protocol,
                src_port=src_port,
                dst_port=dst_port,
                flow_id=flow_id,
                packet_id=packet_id,
            ).items()
            if v is not None
        }
        if summary and filters:
            raise ValueError("Use trace mode for flow and packet filters.")
        if path_switch_id is not None and egress_switch is not None:
            raise ValueError("Pass either path_switch_id or egress_switch.")
        if (path_switch_id is not None or egress_switch is not None) and not summary:
            raise ValueError("Path counts require summary=true.")
        if end_ns is not None and end_ns < start_ns:
            return []
        end = end_ns if end_ns is not None else 2**63 - 1
        command = (
            f"python3 /collector.py --output {INT_REPORTS} --page "
            f"{start_ns:d} {end:d} {min(1000, max(1, limit)):d} {offset:d}"
        )
        if summary:
            command += " --summary"
            if path_switch_id is not None:
                command += f" --path-switch-id {path_switch_id:d}"
            elif egress_switch is not None:
                command += " --path-switch " + shlex.quote(egress_switch)
        elif filters:
            command += " --filters " + shlex.quote(json.dumps(filters))
        resolver = getattr(self, "resolve_role_node", None)
        collector_node = (
            resolver(
                role=NodeRole.INFRASTRUCTURE,
                capability="telemetry",
                default="collector",
            )
            if callable(resolver)
            else "collector"
        )
        if not isinstance(collector_node, str) or not collector_node:
            collector_node = "collector"
        raw = self.exec_cmd_checked(collector_node, command, timeout=20, retries=0)
        return [json.loads(line) for line in reversed(raw.splitlines())]


class KatharaTelemetryAPI(KatharaBaseAPI, TelemetryAPIMixin):
    """Kathara API for observed INT-MD telemetry."""

    pass
