"""Read kernel token-bucket port profiles."""

import json


def tbf_shape(tc_json: str, *, dev: str | None = None) -> dict | None:
    """Rate (bit/s), bucket and queue limit (bytes) of the root TBF in ``tc -j``.

    ``tc`` reports a TBF queue as a latency; the byte limit it was configured
    with is ``rate * latency + burst``.
    """
    try:
        qdiscs = json.loads(tc_json)
    except (TypeError, ValueError):
        return None
    for qdisc in qdiscs if isinstance(qdiscs, list) else []:
        if qdisc.get("kind") != "tbf" or not qdisc.get("root"):
            continue
        if dev is not None and qdisc.get("dev") != dev:
            continue
        options = qdisc.get("options") or {}
        rate, burst = options.get("rate"), options.get("burst")
        if not isinstance(rate, int) or not isinstance(burst, int):
            return None
        limit = options.get("limit")
        lat = options.get("lat")
        if not isinstance(limit, int) and isinstance(lat, int | float):
            limit = round(rate * lat / 1e6 + burst)
        return {"rate_bps": rate * 8, "burst_bytes": burst, "limit_bytes": limit}
    return None
