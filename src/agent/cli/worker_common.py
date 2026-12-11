"""Helpers shared by the CLI agent workers."""

from __future__ import annotations

import asyncio
from typing import Any

from agent.utils.usage import normalize_usage


async def drain_stderr(proc: asyncio.subprocess.Process, chunks: list[bytes]) -> None:
    """Read ``proc.stderr`` to EOF, appending each chunk to *chunks*."""
    assert proc.stderr is not None
    while True:
        chunk = await proc.stderr.read(4096)
        if not chunk:
            break
        chunks.append(chunk)


class ResponseFlushMixin:
    """Writes the open model response as one ``llm_end`` log event."""

    def _flush_response(self, usage: Any | None = None) -> None:
        """Write the open model response as one ``llm_end``."""
        if not self._response_open:
            return
        payload: dict[str, Any] = {
            "text": "\n".join(self._response_text),
            "usage_metadata": normalize_usage(usage) if usage is not None else {},
        }
        if self._response_reasoning:
            payload["reasoning_content"] = "\n\n".join(self._response_reasoning)
        self._logger.log("llm_end", payload)
        self._response_open = False
        self._response_text = []
        self._response_reasoning = []
