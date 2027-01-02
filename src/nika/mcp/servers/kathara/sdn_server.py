"""MCP tools for ONOS + OVS Clos fabric (sdn_l3_clos)."""

from __future__ import annotations

import json

from mcp.server.fastmcp import FastMCP

from nika.mcp.session_context import cached_session_api, get_lab_name, get_session_meta
from nika.service.kathara import KatharaSdnAPI

mcp = FastMCP("kathara_sdn_mcp_server")
_DEFAULT_API_CLS = KatharaSdnAPI
_DEFAULT_GET_LAB_NAME = get_lab_name
_DEFAULT_GET_SESSION_META = get_session_meta


def _api() -> KatharaSdnAPI:
    if (
        KatharaSdnAPI is not _DEFAULT_API_CLS
        or get_lab_name is not _DEFAULT_GET_LAB_NAME
        or get_session_meta is not _DEFAULT_GET_SESSION_META
    ):
        return KatharaSdnAPI(lab_name=get_lab_name(), session_meta=get_session_meta())
    return cached_session_api(
        "kathara_sdn",
        lambda meta: KatharaSdnAPI(
            lab_name=str(
                meta.get("lab_name")
                or (meta.get("scenario_params") or {}).get("lab_name")
                or get_lab_name()
            ),
            session_meta=meta,
        ),
        cache_tag=KatharaSdnAPI,
    )


@mcp.tool()
def sdn_onos_rest(path: str, device: str | None = None) -> str:
    """GET an ONOS REST API path (e.g. /onos/v1/devices, /onos/v1/flows).

    Runs curl from fabric_mgr against the lab ONOS controller. Returns a
    compact summary first (item counts, per-device counts, states), then the
    JSON body. Pass device (e.g. of:0000000000000001) to keep only that
    device's items.
    """
    return json.dumps(_api().sdn_onos_rest(path, device), indent=2, default=str)


if __name__ == "__main__":
    mcp.run(transport="stdio")
