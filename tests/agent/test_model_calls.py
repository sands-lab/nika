"""Benchmark contract: the host records model and tool calls, and counts steps.

``max_steps`` is a number of LLM requests per phase, counted and enforced by
the model proxy; ``model_calls.jsonl`` and ``tool_calls.jsonl`` are the
authoritative records the evaluator reads.
"""

from __future__ import annotations

import json
import threading
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from starlette.testclient import TestClient

from agent.protocols import DIAGNOSIS, SUBMISSION
from nika.agents.sandbox.config import resolve_sandbox_config
from nika.agents.sandbox.manager import SandboxManager, SandboxSession
from nika.agents.sandbox.model_calls import (
    ModelCallLog,
    model_call_metrics,
)
from nika.agents.sandbox.model_proxy import create_model_proxy_app, start_model_proxy
from nika.evaluator.trace_parser import AgentTraceParser
from nika.mcp.gateway.tool_log import record_tool_call, tool_result

pytestmark = pytest.mark.unit

_CHAT = {
    "choices": [{"message": {"role": "assistant", "content": "link down"}}],
    "usage": {"prompt_tokens": 10, "completion_tokens": 4},
}


@pytest.fixture
def upstream() -> Iterator[str]:
    """OpenAI-compatible stand-in that answers every request with ``_CHAT``."""

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("content-length") or 0))
            body = json.dumps(_CHAT).encode()
            self.send_response(503 if self.headers.get("x-overloaded") else 200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _sse(*events: dict) -> bytes:
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


_MESSAGE_START = {
    "type": "message_start",
    "message": {
        "type": "message",
        "role": "assistant",
        "id": "msg_1",
        "model": "claude-test",
        "content": [],
        "usage": {
            "input_tokens": 5,
            "cache_creation_input_tokens": 3,
            "cache_read_input_tokens": 7,
            "output_tokens": 1,
        },
    },
}
_ANTHROPIC_REPLY = _sse(
    _MESSAGE_START,
    *(
        {
            "type": "content_block_start",
            "index": index,
            "content_block": {
                "type": "tool_use",
                "id": f"toolu_{index}",
                "name": name,
                "input": {},
            },
        }
        for index, name in enumerate(("ping_pair", "show_ip_route"))
    ),
    {
        "type": "message_delta",
        "delta": {"stop_reason": "tool_use"},
        "usage": {"output_tokens": 8},
    },
    {"type": "message_stop"},
)


@pytest.fixture
def anthropic_upstream():
    exchanges = []

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers["content-length"]))
            exchanges.append((self.path, self.headers.get("x-api-key")))
            chunks = {
                "sse_error": _sse(
                    _MESSAGE_START,
                    {"type": "error", "error": {"type": "overloaded_error"}},
                ),
                "truncated": _sse(_MESSAGE_START),
                "named_error": _ANTHROPIC_REPLY
                + b'event: error\r\ndata: {"message":\r\ndata: "overloaded"}\r\n\r\n',
                "malformed": _sse({"choices": [None]}),
            }
            scenario = self.headers.get("x-test-response")
            metadata = self.path.endswith("/count_tokens")
            raw = (
                b'{"input_tokens":15}'
                if metadata
                else chunks.get(scenario, _ANTHROPIC_REPLY)
            )
            status = {"invalid": 400, "rate_limited": 429, "overloaded": 503}
            self.send_response(status.get(scenario, 200))
            self.send_header(
                "content-type", "application/json" if metadata else "text/event-stream"
            )
            self.send_header(
                "content-length", str(len(raw) + (scenario == "truncated"))
            )
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", exchanges
        finally:
            server.shutdown()
            thread.join()


def test_claude_proxy_counts_parallel_tool_reply_once_per_phase(
    tmp_path: Path, monkeypatch, anthropic_upstream
) -> None:
    upstream, exchanges = anthropic_upstream
    monkeypatch.setenv("ANTHROPIC_API_KEY", "host-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"{upstream}/v1")
    log = ModelCallLog(tmp_path / "model_calls.jsonl", max_requests=1)
    request = {"model": "claude-test", "stream": True, "messages": []}
    with ExitStack() as stack:
        _, env = start_model_proxy(
            stack,
            env_file=tmp_path / ".env",
            agent_type="cli.claude",
            provider="anthropic",
            bind_host="127.0.0.1",
            agent_host="127.0.0.1",
            call_log=log,
        )
        proxy = stack.enter_context(
            httpx.Client(
                base_url=env["ANTHROPIC_BASE_URL"],
                headers={"x-api-key": env["ANTHROPIC_API_KEY"]},
            )
        )
        assert proxy.post("/v1/messages/count_tokens", json=request).is_success
        assert (
            proxy.post("/v1/messages?beta=true", json=request).content
            == _ANTHROPIC_REPLY
        )
        assert proxy.post("/v1/messages", json=request).status_code == 400
        log.set_phase(SUBMISSION)
        assert proxy.post("/v1/messages", json=request).is_success
    assert exchanges == [
        ("/v1/messages/count_tokens", "host-key"),
        ("/v1/messages?beta=true", "host-key"),
        ("/v1/messages", "host-key"),
    ]
    trace = tmp_path / "messages.jsonl"
    for invalid_trace in (
        None,
        b'{"phase":"diagnosis","event":"result","claude_event":{"num_turns":42}}\n\xff{',
    ):
        if invalid_trace is not None:
            trace.write_bytes(invalid_trace)
        diagnosis = AgentTraceParser(str(trace)).parse_trace()
        submission = AgentTraceParser(str(trace), phase_filter=SUBMISSION).parse_trace()
        both = AgentTraceParser(str(trace), phase_filter=None).parse_trace()
        for metrics in (diagnosis, submission):
            assert (metrics["steps"], metrics["in_tokens"], metrics["out_tokens"]) == (
                1,
                15,
                8,
            )
        assert (both["steps"], both["in_tokens"], both["out_tokens"]) == (2, 30, 16)


@pytest.mark.parametrize(
    ("scenario", "reported_input"),
    [
        ("sse_error", 15),
        ("named_error", 15),
        ("truncated", 15),
        ("rate_limited", 0),
        ("overloaded", 0),
        ("malformed", 0),
    ],
)
def test_failed_anthropic_exchange_is_recorded_and_can_be_retried(
    tmp_path: Path, anthropic_upstream, scenario: str, reported_input: int
) -> None:
    upstream, exchanges = anthropic_upstream
    log = ModelCallLog(tmp_path / "model_calls.jsonl", max_requests=1)
    with TestClient(
        create_model_proxy_app(upstream, token="t", call_log=log),
        raise_server_exceptions=False,
    ) as proxy:
        headers = {"x-api-key": "t"}
        proxy.post(
            "/v1/messages", headers={**headers, "x-test-response": scenario}, json={}
        )
        failed_metrics = model_call_metrics(log.path)
        assert failed_metrics["steps"] == 0
        assert failed_metrics["in_tokens"] == reported_input
        assert proxy.post("/v1/messages", headers=headers, json={}).is_success
    assert len(exchanges) == 2
    assert [
        json.loads(row)["completed"] for row in log.path.read_text().splitlines()
    ] == [False, True]
    assert model_call_metrics(log.path)["steps"] == 1


def test_upstream_client_error_uses_the_budget_and_provider_failures_do_not(
    tmp_path: Path, anthropic_upstream
) -> None:
    upstream, exchanges = anthropic_upstream
    log = ModelCallLog(tmp_path / "model_calls.jsonl", max_requests=1)
    keys = iter(["t", RuntimeError("refresh failed")])

    def credential() -> str:
        key = next(keys, "t")
        if isinstance(key, Exception):
            raise key
        return key

    app = create_model_proxy_app(upstream, token="t", api_key=credential, call_log=log)
    with TestClient(app, raise_server_exceptions=False) as proxy:
        headers = {"x-api-key": "t"}

        def send(scenario: str | None = None) -> int:
            extra = {"x-test-response": scenario} if scenario else {}
            return proxy.post(
                "/v1/messages", headers={**headers, **extra}, json={}
            ).status_code

        # Provider failures release their reservation: the budget of 1 survives.
        assert send("rate_limited") == 429
        assert send() == 502  # credential refresh failed
        assert send("overloaded") == 503
        send("truncated")  # 2xx stream that breaks off
        assert not log.exhausted.is_set()
        # A deterministic upstream 400 keeps its charge.
        assert send("invalid") == 400
        assert send() == 400 and log.exhausted.is_set()
    statuses = [json.loads(row)["status"] for row in log.path.read_text().splitlines()]
    assert statuses == [429, 502, 503, 200, 400, 400]
    assert len(exchanges) == 4
    assert model_call_metrics(log.path)["steps"] == 0


def test_pending_slot_and_failed_refresh_keep_their_admission_phase(
    tmp_path: Path, upstream: str
) -> None:
    waiting = threading.Event()
    release = threading.Event()

    def credential() -> str:
        if not waiting.is_set():
            waiting.set()
            if release.wait(5):
                raise RuntimeError("refresh failed")
        return "host-key"

    log = ModelCallLog(tmp_path / "model_calls.jsonl", max_requests=1)
    app = create_model_proxy_app(upstream, token="t", api_key=credential, call_log=log)
    with TestClient(app) as proxy, ThreadPoolExecutor(max_workers=1) as executor:
        headers = {"authorization": "Bearer t"}
        pending = executor.submit(proxy.post, "/responses", headers=headers, json={})
        try:
            assert waiting.wait(5)
            log.set_phase(DIAGNOSIS)
            assert proxy.post("/responses", headers=headers, json={}).status_code == 429
            assert not log.exhausted.is_set()
            log.set_phase(SUBMISSION)
            assert proxy.post("/responses", headers=headers, json={}).is_success
        finally:
            release.set()
        assert pending.result(timeout=5).status_code == 502
        assert proxy.post("/responses", headers=headers, json={}).status_code == 400
    rows = sorted(
        (json.loads(line) for line in log.path.read_text().splitlines()),
        key=lambda row: row["seq"],
    )
    assert [(row["phase"], row["status"]) for row in rows] == [
        (DIAGNOSIS, 502),
        (DIAGNOSIS, 429),
        (SUBMISSION, 200),
        (SUBMISSION, 400),
    ]
    assert model_call_metrics(log.path, phase=SUBMISSION)["steps"] == 1


async def test_request_body_from_previous_phase_cannot_spend_submission_budget(
    tmp_path: Path, upstream: str
) -> None:
    log = ModelCallLog(tmp_path / "model_calls.jsonl", max_requests=1)
    app = create_model_proxy_app(upstream, token="t", call_log=log)

    async def body() -> AsyncIterator[bytes]:
        yield b"{"
        log.set_phase(SUBMISSION)
        yield b"}"

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://proxy"
        ) as proxy,
    ):
        headers = {"authorization": "Bearer t"}
        stale = await proxy.post("/responses", headers=headers, content=body())
        assert stale.status_code == 409
        assert (await proxy.post("/responses", headers=headers, json={})).is_success
    rows = [json.loads(line) for line in log.path.read_text().splitlines()]
    assert [(row["phase"], row["status"]) for row in rows] == [
        (DIAGNOSIS, 409),
        (SUBMISSION, 200),
    ]


def test_runner_waits_for_budget_stop_before_advancing(tmp_path, monkeypatch) -> None:
    stopping = threading.Event()
    runner_exited = threading.Event()
    finish_stop = threading.Event()

    def stop(_sandbox: str) -> None:
        stopping.set()
        assert finish_stop.wait(5)

    def wait() -> int:
        assert stopping.wait(5)
        runner_exited.set()
        return 0

    proc = SimpleNamespace(stdout=(), wait=wait, kill=lambda: None)
    backend = SimpleNamespace(
        workspace_path=str, exec_stream=lambda _sandbox, _command: proc
    )
    manager = SandboxManager(resolve_sandbox_config(), backend=backend)
    monkeypatch.setattr(manager, "_kill_runner_tree", stop)
    log = ModelCallLog(tmp_path / "model_calls.jsonl", max_requests=0)
    log.admit(DIAGNOSIS, generation=True)
    session = SandboxSession("sandbox", tmp_path, 0, call_log=log)
    with ThreadPoolExecutor(max_workers=1) as executor:
        run = executor.submit(
            manager._run_step,
            sandbox_session=session,
            phase=DIAGNOSIS,
            stream_output=False,
            timeout_sec=None,
            budget_sec=0,
        )
        try:
            assert runner_exited.wait(5)
            with pytest.raises(TimeoutError):
                run.result(timeout=0.15)
        finally:
            finish_stop.set()
        assert run.result(timeout=5) is True


@pytest.mark.parametrize(
    ("origin", "stream", "adds_usage"),
    [
        ("https://api.openai.com/v1", True, True),
        ("https://api.openai.com/v1", False, False),
        ("https://compatible.example/v1", True, False),
    ],
)
def test_chat_proxy_requests_stream_usage_only_from_openai(
    tmp_path: Path, monkeypatch, origin: str, stream: bool, adds_usage: bool
) -> None:
    async_client = httpx.AsyncClient
    request = {"model": "gpt-test", "stream": stream, "messages": []}

    def reply(upstream: httpx.Request) -> httpx.Response:
        expected = (
            {**request, "stream_options": {"include_usage": True}}
            if adds_usage
            else request
        )
        assert json.loads(upstream.content) == expected
        if not stream:
            return httpx.Response(200, json=_CHAT)
        return httpx.Response(
            200,
            content=_sse(
                {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 4}}
            ),
            headers={"content-type": "text/event-stream"},
        )

    def client(**kwargs):
        return async_client(transport=httpx.MockTransport(reply), **kwargs)

    monkeypatch.setattr("nika.agents.sandbox.model_proxy.httpx.AsyncClient", client)
    log = ModelCallLog(tmp_path / "model_calls.jsonl")
    app = create_model_proxy_app(origin, token="t", call_log=log)
    with TestClient(app) as proxy:
        assert proxy.post(
            "/chat/completions", json=request, headers={"authorization": "Bearer t"}
        ).is_success
    assert model_call_metrics(log.path) == {
        "steps": 1,
        "in_tokens": 12 if stream else 10,
        "out_tokens": 4,
        "reasoning_tokens": 0,
    }
    assert json.loads(log.path.read_text())["request"] == request


def test_proxy_records_calls_and_enforces_the_phase_budget(
    tmp_path: Path, upstream: str
) -> None:
    log = ModelCallLog(tmp_path / "model_calls.jsonl", max_requests=2)
    proxy = TestClient(create_model_proxy_app(upstream, token="t", call_log=log))
    headers = {"authorization": "Bearer t"}
    request = {"model": "m", "messages": [{"role": "user", "content": "diagnose"}]}

    # Token counting is not an LLM request.
    assert proxy.post("/v1/messages/count_tokens", headers=headers, json={}).is_success
    for _ in range(2):
        reply = proxy.post("/v1/chat/completions", headers=headers, json=request)
        assert reply.json() == _CHAT
    refused = proxy.post("/v1/chat/completions", headers=headers, json=request)
    assert refused.status_code == 400
    assert log.exhausted.is_set()
    assert log.last_text(DIAGNOSIS) == "link down"

    # Each phase has its own budget; requests the provider fails are free.
    log.set_phase(SUBMISSION)
    assert not log.exhausted.is_set()
    overloaded = {**headers, "x-overloaded": "1"}
    for _ in range(3):
        reply = proxy.post("/v1/chat/completions", headers=overloaded, json=request)
        assert reply.status_code == 503
    for _ in range(2):
        reply = proxy.post("/v1/chat/completions", headers=headers, json=request)
        assert reply.is_success

    rows = [json.loads(line) for line in log.path.read_text().splitlines()]
    assert [(r["phase"], r["llm_request"], r["status"]) for r in rows] == [
        (DIAGNOSIS, False, 200),
        (DIAGNOSIS, True, 200),
        (DIAGNOSIS, True, 200),
        (DIAGNOSIS, True, 400),
        *[(SUBMISSION, True, 503)] * 3,
        *[(SUBMISSION, True, 200)] * 2,
    ]
    # The record keeps what the agent sent and received.
    assert rows[1]["request"] == request and rows[1]["response"] == _CHAT
    assert model_call_metrics(log.path) == {
        "steps": 2,
        "in_tokens": 20,
        "out_tokens": 8,
        "reasoning_tokens": 0,
    }


@pytest.mark.parametrize(("outcome", "steps"), [("incomplete", 1), ("failed", 0)])
def test_responses_terminal_usage_with_no_sse_content_type(
    tmp_path: Path, outcome: str, steps: int
) -> None:
    completed = {
        "type": f"response.{outcome}",
        "response": {
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "link"}],
                }
            ],
            "usage": {"input_tokens": 12, "output_tokens": 3},
        },
    }
    raw = _sse(completed)
    log = ModelCallLog(tmp_path / "model_calls.jsonl")
    seq, _ = log.admit(DIAGNOSIS, generation=True)
    log.record(
        seq=seq,
        phase=DIAGNOSIS,
        counted=True,
        method="POST",
        path="/responses",
        request=b'{"model":"m"}',
        status=200,
        response=raw,
        streamed=False,
        started=0.0,
    )
    assert model_call_metrics(log.path) == {
        "steps": steps,
        "in_tokens": 12,
        "out_tokens": 3,
        "reasoning_tokens": 0,
    }
    assert log.last_text(DIAGNOSIS, wait_sec=0) == ("link" if steps else "")


def test_evaluator_prefers_the_host_records(tmp_path: Path) -> None:
    """The agent-written trace cannot raise or lower the scored counts."""
    trace = tmp_path / "messages.jsonl"
    trace.write_text(
        "".join(
            json.dumps({"timestamp": f"2026-01-01T00:00:0{i}+00:00", **event}) + "\n"
            for i, event in enumerate(
                [
                    {"phase": DIAGNOSIS, "event": "llm_end"},
                    {"phase": DIAGNOSIS, "event": "tool_start"},
                ]
            )
        )
    )
    log = ModelCallLog(tmp_path / "model_calls.jsonl")
    for _ in range(3):
        seq, _ = log.admit(DIAGNOSIS, generation=True)
        log.record(
            seq=seq,
            phase=DIAGNOSIS,
            counted=True,
            method="POST",
            path="/v1/chat/completions",
            request=b"{}",
            status=200,
            response=json.dumps(_CHAT).encode(),
            streamed=False,
            started=0.0,
        )
    for is_error in (False, True):
        record_tool_call(
            str(tmp_path),
            phase=DIAGNOSIS,
            server="kathara_base_mcp_server",
            tool="exec_shell",
            arguments={"host_name": "pc1"},
            is_error=is_error,
            output="",
        )
    metrics = AgentTraceParser(str(trace)).parse_trace()
    assert (metrics["steps"], metrics["tool_calls"], metrics["tool_errors"]) == (
        3,
        2,
        1,
    )
    assert (metrics["in_tokens"], metrics["out_tokens"]) == (30, 12)
    assert metrics["time_taken"] == 1


def test_tool_result_reads_json_and_event_stream_bodies() -> None:
    ok = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"content": [{"type": "text", "text": "up"}]},
    }
    failed = {"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "content": []}}
    assert tool_result(json.dumps(ok).encode(), "application/json") == (False, "up")
    sse = f"event: message\ndata: {json.dumps(failed)}\n\n".encode()
    assert tool_result(sse, "text/event-stream")[0] is True


def test_fixed_model_refuses_other_models_without_upstream_call(tmp_path, upstream):
    log = ModelCallLog(
        tmp_path / "model_calls.jsonl", max_requests=1, expected_model="fixed"
    )
    with TestClient(create_model_proxy_app(upstream, token="t", call_log=log)) as proxy:
        headers = {"authorization": "Bearer t"}
        refused = proxy.post("/v1/responses", headers=headers, json={"model": "other"})
        assert refused.status_code == 400
        assert "fixed run model" in refused.text
        accepted = proxy.post(
            "/v1/chat/completions", headers=headers, json={"model": "fixed"}
        )
        assert accepted.status_code == 200
    rows = [json.loads(line) for line in log.path.read_text().splitlines()]
    assert [r["status"] for r in rows] == [400, 200]


@pytest.mark.parametrize("expected_model", [None, "fixed"])
def test_context_compaction_uses_request_budget_and_async_side_routes_are_refused(
    tmp_path, upstream, expected_model
):
    log = ModelCallLog(
        tmp_path / "model_calls.jsonl", max_requests=1, expected_model=expected_model
    )
    with TestClient(create_model_proxy_app(upstream, token="t", call_log=log)) as proxy:
        headers = {"authorization": "Bearer t"}
        for path in ("/v1/batches", "/v1/messages/batches", "/v1/responses"):
            blocked = proxy.post(
                path, headers=headers, json={"model": "fixed", "background": True}
            )
            assert blocked.status_code == 400
        metadata = proxy.post(
            "/v1/messages/count_tokens", headers=headers, json={"model": "fixed"}
        )
        assert metadata.status_code == 200
        compact = proxy.post(
            "/v1/responses/compact",
            headers=headers,
            json={"model": "fixed", "input": []},
        )
        assert compact.status_code == 200
        refused = proxy.post(
            "/v1/responses", headers=headers, json={"model": "fixed", "input": []}
        )
        assert refused.status_code == 400 and log.exhausted.is_set()
    rows = [json.loads(line) for line in log.path.read_text().splitlines()]
    assert [r["llm_request"] for r in rows] == [False, False, True, False, True, True]
