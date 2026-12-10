import json
from collections import Counter
from typing import Literal

from mcp.server.fastmcp import FastMCP

from nika.mcp.session_context import get_lab_name
from nika.service.kathara import KatharaTelemetryAPI

mcp = FastMCP("kathara_telemetry_mcp_server")


@mcp.tool()
def int_query_telemetry(
    start_time: str,
    end_time: str | None = None,
    src: str | None = None,
    dst: str | None = None,
    protocol: str | None = None,
    src_port: int | None = None,
    dst_port: int | None = None,
    flow_id: str | None = None,
    packet_id: str | None = None,
    limit: int = 20,
    offset: int = 0,
    view: Literal["traces", "delivery"] = "traces",
    egress_switch: str | None = None,
    egress_port: int | None = None,
    downstream_switch: str | None = None,
    summary: bool = False,
) -> dict:
    """Return a bounded page of INT traces, newest page first.

    On the gateway fabric, hop_latency is measured in nanoseconds and
    queue_occupancy in modeled egress queue packets. packet_timestamp is Unix time in nanoseconds.

    Set summary=true to query ten-second per-port statistics over the last 15 minutes.
    Summary rows cover whole buckets overlapping the requested interval and all flows.
    Follow next_offset with the same filters and a fixed end_time to read older traces.
    Use delivery view to count mature packet traces observed at an egress.
    Missing counts exclude the in-flight grace period. Queue measurements accompany the counts.
    """
    if summary and (view == "delivery" or downstream_switch is not None):
        raise ValueError("Delivery counts require packet traces.")
    rows = KatharaTelemetryAPI(lab_name=get_lab_name()).int_query_telemetry(
        start_time=start_time,
        end_time=end_time,
        src=src,
        dst=dst,
        protocol=protocol,
        src_port=src_port,
        dst_port=dst_port,
        flow_id=flow_id,
        packet_id=packet_id,
        limit=min(max(limit, 1), 1000),
        offset=offset,
        **(
            {"egress_switch": egress_switch, "egress_port": egress_port}
            if egress_switch is not None or egress_port is not None
            else {}
        ),
        summary=summary,
    )

    if view == "delivery":
        selected = [
            hop
            for row in rows
            for hop in row.get("hop_sequence", [])
            if (egress_switch is None or hop.get("switch") == egress_switch)
            and (egress_port is None or hop.get("egress_port") == egress_port)
        ]

        def crossed(row):
            if downstream_switch is not None:
                return downstream_switch in row.get("arrival_switches", []) or any(
                    hop.get("switch") == downstream_switch
                    for hop in row.get("hop_sequence", [])
                )
            return bool(row.get("sink_seen"))

        delivered = sum(crossed(row) for row in rows)
        result = {
            "observed": len(rows),
            "delivered": delivered,
            "missing": len(rows) - delivered,
            "max_queue_occupancy": max(
                (hop["queue_occupancy"] for hop in selected), default=None
            ),
            "egress_switch": egress_switch,
            "egress_port": egress_port,
            "downstream_switch": downstream_switch,
            "offset": offset,
            "next_offset": offset + len(rows) if rows else None,
        }
        if egress_switch is not None and egress_port is None:
            delivered_by_port = Counter()
            lost_by_port = Counter()
            for row in rows:
                hops = row.get("hop_sequence") or []
                if row.get("sink_seen"):
                    for hop in hops:
                        if hop.get("switch") == egress_switch:
                            delivered_by_port[hop["egress_port"], row["dst"]] += 1
                elif hops and hops[-1].get("switch") == egress_switch:
                    lost_by_port[hops[-1]["egress_port"], row["dst"]] += 1
            result["destinations"] = [
                {
                    "egress_port": port,
                    "dst": dst,
                    "delivered": delivered_by_port[port, dst],
                    "lost": lost_by_port[port, dst],
                }
                for port, dst in sorted(delivered_by_port.keys() | lost_by_port.keys())
            ]
        return result
    page = {"records": rows, "offset": offset, "next_offset": None}
    while rows and len(json.dumps(page, indent=2)) > 7000:
        if len(rows) == 1:
            return {
                "error": "Trace exceeds the output budget; narrow the flow filters or use delivery view",
                "trace": {
                    key: rows[0].get(key)
                    for key in (
                        "flow_id",
                        "packet_id",
                        "src",
                        "dst",
                        "sink_seen",
                        "trace_complete",
                    )
                },
                "hop_count": len(rows[0].get("hop_sequence", [])),
                "offset": offset,
            }
        rows.pop(0)
    if rows:
        page["next_offset"] = offset + len(rows)
    return page


if __name__ == "__main__":
    mcp.run(transport="stdio")
