import json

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
    summary: bool = False,
    path_switch_id: int | None = None,
    egress_switch: str | None = None,
) -> dict:
    """Return a bounded page of INT-MX traces, newest page first.

    Set summary=true to query ten-second per-port statistics over the last 15 minutes.
    Summaries group received reports in whole buckets overlapping the requested interval.
    Add egress_switch (switch name) or path_switch_id to summarize finalized
    traces per egress port on that switch.
    Follow next_offset with fixed absolute time bounds, mode and filters.
    """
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
        summary=summary,
        path_switch_id=path_switch_id,
        egress_switch=egress_switch,
    )

    records = []
    page = {"records": records, "offset": offset, "next_offset": None}
    for row in reversed(rows):
        records.append(row)
        page["next_offset"] = offset + len(records)
        if len(json.dumps(page, indent=2)) <= 7000:
            continue
        records.pop()
        if not records:
            return {
                "error": "Trace exceeds the output budget.",
                "trace": {
                    key: row.get(key)
                    for key in (
                        "flow_id",
                        "packet_id",
                        "src",
                        "dst",
                        "sink_seen",
                        "trace_complete",
                    )
                },
                "hop_count": len(row.get("hop_sequence", [])),
                "offset": offset,
            }
        page["next_offset"] -= 1
        break
    records.reverse()
    return page


if __name__ == "__main__":
    mcp.run(transport="stdio")
