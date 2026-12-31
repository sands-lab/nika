"""MCP tools for live BMv2 / P4Runtime access."""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from nika.mcp.session_context import cached_session_api, get_lab_name
from nika.service.kathara import KatharaBMv2API

mcp = FastMCP("kathara_bmv2_mcp_server")
_DEFAULT_API_CLS = KatharaBMv2API
_DEFAULT_GET_LAB_NAME = get_lab_name


def _api() -> KatharaBMv2API:
    if (
        KatharaBMv2API is not _DEFAULT_API_CLS
        or get_lab_name is not _DEFAULT_GET_LAB_NAME
    ):
        return KatharaBMv2API(lab_name=get_lab_name())
    return cached_session_api(
        "kathara_bmv2",
        lambda meta: KatharaBMv2API(
            lab_name=str(
                meta.get("lab_name")
                or (meta.get("scenario_params") or {}).get("lab_name")
                or get_lab_name()
            ),
            session_meta=meta,
        ),
        cache_tag=KatharaBMv2API,
    )


@mcp.tool()
def p4rt_exec(args: str) -> str:
    """Query live P4Runtime state through the fabric controller (read-only).

    Commands: ``read [--switch NAME]``, ``read-table --switch NAME --table T``,
    ``counters [--switch NAME]``; ``--help`` lists them.
    Example args: ``read``, ``read --switch leaf_1``.
    """
    return _api().p4rt_exec(args)


if __name__ == "__main__":
    mcp.run(transport="stdio")
