import json
from typing import Literal

from mcp.server.fastmcp import FastMCP

from nika.mcp.session_context import cached_session_api, get_lab_name
from nika.service.kathara import KatharaTelemetryAPI

mcp = FastMCP("kathara_telemetry_mcp_server")
_DEFAULT_API_CLS = KatharaTelemetryAPI
_DEFAULT_GET_LAB_NAME = get_lab_name


def _api() -> KatharaTelemetryAPI:
    if (
        KatharaTelemetryAPI is not _DEFAULT_API_CLS
        or get_lab_name is not _DEFAULT_GET_LAB_NAME
    ):
        return KatharaTelemetryAPI(lab_name=get_lab_name())
    return cached_session_api(
        "kathara_telemetry",
        lambda meta: KatharaTelemetryAPI(
            lab_name=str(
                meta.get("lab_name")
                or (meta.get("scenario_params") or {}).get("lab_name")
                or get_lab_name()
            ),
            session_meta=meta,
        ),
        cache_tag=KatharaTelemetryAPI,
    )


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
    view: Literal["traces", "delivery"] = "traces",
    egress_port: int | None = None,
) -> dict:
    """Return a bounded page of INT-MD packet traces, newest page first.

    Set summary=true to query ten-second per-port statistics over the last 15 minutes.
    Summaries group received traces in whole buckets overlapping the requested interval.
    Add egress_switch (switch name) or path_switch_id to count traces per
    egress port on that switch.
    Follow next_offset with fixed absolute time bounds, mode and filters.
    Set view="delivery" with egress_switch or path_switch_id, and optionally
    egress_port, to total those per-port trace counts over every flow in one response.
    """
    api = _api()
    if view == "delivery":
        if egress_switch is None and path_switch_id is None:
            raise ValueError("Delivery view requires egress_switch or path_switch_id.")
        ports = [
            {
                key: value
                for key, value in row.items()
                if key not in ("switch", "switch_id")
            }
            for row in api.int_query_telemetry(
                start_time=start_time,
                end_time=end_time,
                src=src,
                dst=dst,
                protocol=protocol,
                src_port=src_port,
                dst_port=dst_port,
                flow_id=flow_id,
                packet_id=packet_id,
                limit=1000,
                summary=True,
                path_switch_id=path_switch_id,
                egress_switch=egress_switch,
            )
            if egress_port is None or row["egress_port"] == egress_port
        ]
        return {
            "switch": path_switch_id if egress_switch is None else egress_switch,
            "egress_port": egress_port,
            "with_sink": sum(row["with_sink"] for row in ports),
            "ports": ports,
        }
    if egress_port is not None:
        raise ValueError('egress_port requires view="delivery".')

    rows = api.int_query_telemetry(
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
                        "m",
                        "e",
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
