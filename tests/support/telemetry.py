"""Live telemetry probes through the session's MCP gateway."""

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import dataclass

from langchain_mcp_adapters.client import MultiServerMCPClient

from tests.support.integration_pipeline import tool_text_list


def parse_tool_rows(name: str, raw: object) -> list[dict]:
    rows: list[dict] = []
    for text in tool_text_list(raw):
        if not str(text).strip():
            continue
        lowered = str(text).lower()
        for bad in ("traceback", "tool_execution_error", "nika_session_id is not set"):
            assert bad not in lowered, f"{name} looks like an error:\n{text[:800]}"
        item = json.loads(text)
        rows.extend(
            item["rows"]
            if isinstance(item, dict) and "rows" in item
            else item
            if isinstance(item, list)
            else [item]
        )
    return rows


def poll[T](deadline: float, interval: float, probe: Callable[[], T]) -> T:
    value = probe()
    while not value and time.monotonic() < deadline:
        time.sleep(interval)
        value = probe()
    return value


@dataclass
class Telemetry:
    config: dict
    parse_rows: Callable[[str, object], list[dict]] = parse_tool_rows

    def query(self, name: str, **args) -> list[dict]:
        # Each probe runs on a fresh loop, so it needs its own client and tools.
        async def invoke() -> list[dict]:
            client = MultiServerMCPClient(
                connections=self.config, handle_tool_errors=False
            )
            tools = {t.name: t for t in await client.get_tools()}
            assert name in tools
            return self.parse_rows(name, await tools[name].ainvoke(args))

        return asyncio.run(invoke())

    def exporters(self) -> set[str]:
        rows = self.query(
            "flow_top_talkers", start_time="-180", aggregate_by=["router"]
        )
        return {item.get("exporter") for item in rows if item.get("exporter")}
