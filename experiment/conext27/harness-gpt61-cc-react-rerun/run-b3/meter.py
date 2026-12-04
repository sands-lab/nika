"""Loopback OpenAI Responses relay and per-request spend ledger for WP5."""

import asyncio
import fcntl
import hmac
import json
import os
import socket
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import aiohttp
from aiohttp import web

ROOT = Path(__file__).resolve().parent
LEDGER = ROOT / f"usage-{socket.gethostname()}.jsonl"
MODEL = "gpt-6.1-sol"
# WP5_UPSTREAM=openrouter: same model through OpenRouter, cheapest endpoint first (author decision 2026-12-03,
# after the OpenAI Platform credit ran out). OpenRouter reports the charged cost in usage.cost.
OPENROUTER = os.environ.get("WP5_UPSTREAM") == "openrouter"
UPSTREAM = "https://openrouter.ai/api" if OPENROUTER else "https://api.openai.com"
MAX_OUTPUT_TOKENS = 128_000
STOP_USD = Decimal(os.environ.get("B3_STOP_USD", "120"))
MAX_USD = Decimal(os.environ.get("B3_MAX_USD", "150"))
MAX_REQUEST_USD = Decimal(13)  # 1.05M input at up to $10/M and 128K output at $15/M.
PRICE_PER_M = {
    False: tuple(map(Decimal, ("2", "0.10", "2.50", "10"))),
    True: tuple(map(Decimal, ("4", "0.20", "5", "15"))),
}


def usage_record(usage):
    input_tokens = usage["input_tokens"]
    output_tokens = usage["output_tokens"]
    details = usage.get("input_tokens_details") or {}
    cached = details.get("cached_tokens", 0)
    written = details.get("cache_write_tokens", details.get("cache_creation_input_tokens", 0))
    reasoning = (usage.get("output_tokens_details") or {}).get("reasoning_tokens", 0)
    write_details = details.get("cache_write_tokens_details") or {}
    extended_write = write_details.get("ttl_12h_tokens", 0)
    counts = (input_tokens, output_tokens, cached, written, reasoning, extended_write)
    if any(type(count) is not int or count < 0 for count in counts) or cached + written > input_tokens or extended_write > written:
        raise ValueError("Invalid usage counters")
    long_context = input_tokens > 272_000
    normal_price, cached_price, write_price, output_price = PRICE_PER_M[long_context]
    cost = ((input_tokens - cached - written) * normal_price + cached * cached_price
            + (written + extended_write) * write_price + output_tokens * output_price) / 1_000_000
    charged = {}
    if OPENROUTER:
        if not isinstance(usage.get("cost"), (int, float)) or usage["cost"] < 0:
            raise ValueError("OpenRouter usage without cost")
        charged = {"list_usd": str(cost), "upstream": "openrouter"}
        cost = Decimal(str(usage["cost"]))
    return dict(**charged, input_tokens=input_tokens, cached_input_tokens=cached,
                cache_write_input_tokens=written, extended_cache_write_tokens=extended_write,
                output_tokens=output_tokens,
                reasoning_tokens=reasoning, long_context=long_context, usd=str(cost))


def inspect_response(value):
    if "type" in value:
        if value["type"] not in {"response.completed", "response.incomplete", "response.failed"}:
            return None
        value = value.get("response") or {}
    if value.get("usage") is None:
        return None
    if value.get("service_tier") not in ({None, "default", "standard", "flex", "auto"} if OPENROUTER
                                         else {None, "default", "standard"}):
        raise ValueError("Unexpected service tier")
    return {
        "response_id": value.get("id"),
        "response_status": value.get("status"),
        "incomplete_reason": (value.get("incomplete_details") or {}).get("reason"),
        "response_max_output_tokens": value.get("max_output_tokens"),
        **usage_record(value["usage"]),
    }


def read_spend():
    if not LEDGER.exists():
        return Decimal(0), False
    with LEDGER.open() as source:
        fcntl.flock(source, fcntl.LOCK_SH)
        records = [json.loads(line) for line in source]
    return sum((Decimal(r.get("usd", "0")) for r in records), Decimal(0)), any(
        r.get("state") == "unknown_usage" for r in records
    )


def append(record):
    with LEDGER.open("a") as out:
        fcntl.flock(out, fcntl.LOCK_EX)
        out.write(json.dumps(record) + "\n")
        out.flush()
        os.fsync(out.fileno())


def app_for(trial, key, downstream):
    app = web.Application(client_max_size=32 * 1024**2)
    lock = asyncio.Lock()

    async def handle(request):
        auth = request.headers.get("Authorization", "")
        if not hmac.compare_digest(auth, "Bearer " + downstream):
            raise web.HTTPUnauthorized()
        payload = await request.json()
        if payload.get("model") != MODEL or payload.get("background"):
            raise web.HTTPBadRequest()
        if any(t.get("type") not in {"function", "custom"} for t in payload.get("tools") or []):
            raise web.HTTPBadRequest(text="WP5 admits client-side tools only")
        counted = request.path == "/v1/responses/input_tokens"
        requested_max = payload.get("max_output_tokens")
        if not counted:
            payload["max_output_tokens"] = MAX_OUTPUT_TOKENS
            payload["reasoning"] = {**(payload.get("reasoning") or {}), "effort": "high"}
            payload["service_tier"] = "default"
            if OPENROUTER:
                payload["model"] = "openai/" + MODEL
                payload.pop("service_tier")
                payload["provider"] = {"sort": "price"}
        usage = None
        status = None
        request_id = None
        quota = False
        async with lock:
            total, unknown = read_spend()
            if unknown or total >= STOP_USD or total + 2 * MAX_REQUEST_USD > MAX_USD:
                return web.json_response({"error": {"message": "WP5 B3 spend or accounting gate is closed"}}, status=429)
            headers = {"Authorization": "Bearer " + key}
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as client:
                    async with client.post(UPSTREAM + request.path, json=payload,
                                           headers=headers, allow_redirects=False) as upstream:
                        status = upstream.status
                        request_id = upstream.headers.get("x-request-id")
                        if not payload.get("stream") or status >= 400:
                            body = await upstream.read()
                            quota = b"insufficient_quota" in body or (OPENROUTER and status == 402)
                            if status < 300 and not counted:
                                usage = inspect_response(json.loads(body))
                            return web.Response(body=body, status=status, content_type="application/json")
                        stream = web.StreamResponse(status=status, headers={"Content-Type": "text/event-stream"})
                        await stream.prepare(request)
                        disconnected = False
                        async for line in upstream.content:
                            if line.startswith(b"data:"):
                                event = line[5:].strip()
                                if event and event != b"[DONE]":
                                    value = json.loads(event)
                                    if value.get("type") == "error" and \
                                            (value.get("error") or {}).get("type") == "insufficient_quota":
                                        quota = True
                                    elif value.get("type") != "response.failed" or not quota:
                                        usage = inspect_response(value) or usage
                            if not disconnected:
                                try:
                                    await stream.write(line)
                                except ConnectionResetError:
                                    disconnected = True
                        return stream
            finally:
                state = ("count_tokens" if counted and status is not None else
                         "billed" if usage else
                         "http_error" if status is not None and 400 <= status < 500 else "unknown_usage")
                bound = {}
                if quota:
                    # The account has no credit: the request failed unbilled. Stop admitting new trials.
                    state = "quota_error"
                    bound = {"usd": "0", "resolution": "insufficient_quota error; unbilled"}
                    (ROOT / "STOP").touch()
                elif state == "unknown_usage":
                    # Charge the per-request cap so the spend gates stay conservative without closing the host.
                    state = "unknown_usage_bounded"
                    bound = {"usd": str(MAX_REQUEST_USD), "resolution": "no usage event; charged MAX_REQUEST_USD"}
                append({"utc": datetime.now(UTC).isoformat(), "trial": trial, "state": state,
                        "http_status": status, "request_id": request_id,
                        "reasoning_effort": None if counted else "high",
                        "client_max_output_tokens": requested_max,
                        "sent_max_output_tokens": None if counted else MAX_OUTPUT_TOKENS,
                        **(usage or {}), **bound})
                if usage and total < STOP_USD <= total + Decimal(usage["usd"]):
                    with (ROOT / "STATUS.md").open("a") as status_file:
                        status_file.write(f"\nQUESTION: Run B3 on {socket.gethostname()} reached its USD {STOP_USD} pause. Continue?\n")

    app.router.add_post("/v1/responses", handle)
    app.router.add_post("/v1/responses/input_tokens", handle)
    return app


if __name__ == "__main__":
    web.run_app(app_for(sys.argv[1], os.environ["OPENAI_API_KEY"], os.environ["WP5_METER_KEY"]),
                host="127.0.0.1", port=int(os.environ.get("WP5_METER_PORT", "19165")),
                access_log=None, print=None)
