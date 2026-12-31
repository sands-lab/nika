from mcp.server.fastmcp import FastMCP

from nika.mcp.session_context import cached_session_api, get_lab_name, get_session_meta
from nika.service.kathara import KatharaFRRAPI

mcp = FastMCP("kathara_frr_mcp_server")
_DEFAULT_API_CLS = KatharaFRRAPI
_DEFAULT_GET_LAB_NAME = get_lab_name
_DEFAULT_GET_SESSION_META = get_session_meta


def _api() -> KatharaFRRAPI:
    if (
        KatharaFRRAPI is not _DEFAULT_API_CLS
        or get_lab_name is not _DEFAULT_GET_LAB_NAME
        or get_session_meta is not _DEFAULT_GET_SESSION_META
    ):
        return KatharaFRRAPI(lab_name=get_lab_name(), session_meta=get_session_meta())
    return cached_session_api(
        "kathara_frr",
        lambda meta: KatharaFRRAPI(
            lab_name=str(
                meta.get("lab_name")
                or (meta.get("scenario_params") or {}).get("lab_name")
                or get_lab_name()
            ),
            session_meta=meta,
        ),
        cache_tag=KatharaFRRAPI,
    )


@mcp.tool()
def frr_get_rpki_status(device: str, prefix: str | None = None) -> str:
    """Get RPKI/RTR status and optional per-prefix validation detail.

    Without prefix: cache connection and validation summary.
    With prefix: VRP / origin ASN / validation state when available.
    """
    return _api().frr_get_rpki_status(device, prefix=prefix)


if __name__ == "__main__":
    mcp.run(transport="stdio")
