"""Benchmark contract: the host records model and tool calls, and counts steps.

``max_steps`` is a number of LLM requests per phase, counted and enforced by
the model proxy; ``model_calls.jsonl`` and ``tool_calls.jsonl`` are the
authoritative records the evaluator reads.
"""

from __future__ import annotations

import json
import threading
from collections import deque
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field
from http.client import HTTPMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from starlette.testclient import TestClient

from agent.protocols import DIAGNOSIS, SUBMISSION
from nika.agents.sandbox.config import resolve_sandbox_config
from nika.agents.sandbox.manager import SandboxManager, SandboxSession
from nika.agents.sandbox.model_calls import ModelCallLog, model_call_metrics
from nika.agents.sandbox.model_proxy import create_model_proxy_app, start_model_proxy
from nika.evaluation.trace_parser import AgentTraceParser
from nika.mcp.gateway.tool_log import record_tool_call, tool_result

pytestmark = pytest.mark.unit

_CHAT = {
    "choices": [{"message": {"role": "assistant", "content": "link down"}}],
    "usage": {"prompt_tokens": 10, "completion_tokens": 4},
}


@pytest.fixture(name="log")
def one_request_per_phase(tmp_path: Path) -> ModelCallLog:
    return ModelCallLog(tmp_path / "model_calls.jsonl", max_requests=1)


def _rows(log: ModelCallLog) -> list[dict]:
    return [json.loads(line) for line in log.path.read_text().splitlines()]


def _assert_usage(log, *, steps, inputs, outputs):
    assert model_call_metrics(log.path) == {
        "steps": steps,
        "in_tokens": inputs,
        "out_tokens": outputs,
        "reasoning_tokens": 0,
    }


@dataclass
class _Upstream:
    url: str
    replies: deque[httpx.Response] = field(default_factory=deque)
    requests: list[tuple[str, HTTPMessage]] = field(default_factory=list)


@pytest.fixture
def upstream() -> Iterator[_Upstream]:
    """Serve queued replies over HTTP, then answer normally for retries."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("content-length") or 0))
            endpoint.requests.append((self.path, self.headers))
            replies = endpoint.replies
            reply = replies.popleft() if replies else httpx.Response(200, json=_CHAT)
            self.send_response(reply.status_code)
            for key, value in reply.headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(reply.content)

        def log_message(self, *args) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        endpoint = _Upstream(f"http://127.0.0.1:{server.server_port}")
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        try:
            yield endpoint
        finally:
            server.shutdown()
            thread.join()


def _proxy(
    url: str, log: ModelCallLog, *, api_key="", broken_stream=False
) -> TestClient:
    app = create_model_proxy_app(url, token="t", call_log=log, api_key=api_key)
    return TestClient(
        app,
        headers={"authorization": "Bearer t"},
        raise_server_exceptions=not broken_stream,
    )


def test_proxy_swaps_the_agent_token_for_the_upstream_credential(upstream) -> None:
    """API keys keep their header. Subscription logins add their own headers."""
    app = create_model_proxy_app(upstream.url, token="t", api_key="k")
    with TestClient(app) as proxy:
        invalid = proxy.post("/v1/messages", headers={"x-api-key": "bad"})
        assert invalid.status_code == 401
        assert not upstream.requests
        assert proxy.post("/v1/messages", headers={"x-api-key": "t"}).status_code == 200
    _, headers = upstream.requests[-1]
    assert headers["x-api-key"] == "k"
    assert "authorization" not in headers

    login = create_model_proxy_app(
        upstream.url,
        token="t",
        api_key=lambda: "access",
        extra_headers={"chatgpt-account-id": "account"},
    )
    with TestClient(login) as proxy:
        response = proxy.post("/responses", headers={"authorization": "Bearer t"})
    assert response.status_code == 200
    _, headers = upstream.requests[-1]
    assert headers["authorization"] == "Bearer access"
    assert headers["chatgpt-account-id"] == "account"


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


def _stream(body: bytes, *, status=200, truncated=False) -> httpx.Response:
    return httpx.Response(
        status,
        content=body,
        headers={
            "content-type": "text/event-stream",
            "content-length": str(len(body) + truncated),
        },
    )


def test_claude_proxy_counts_parallel_tool_reply_once_per_phase(
    tmp_path: Path, monkeypatch, upstream, log
) -> None:
    upstream.replies.extend(
        [
            httpx.Response(200, json={"input_tokens": 15}),
            _stream(_ANTHROPIC_REPLY),
            _stream(_ANTHROPIC_REPLY),
        ]
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "host-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"{upstream.url}/v1")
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
    assert [(path, headers["x-api-key"]) for path, headers in upstream.requests] == [
        ("/v1/messages/count_tokens", "host-key"),
        ("/v1/messages?beta=true", "host-key"),
        ("/v1/messages", "host-key"),
    ]
    trace = tmp_path / "messages.jsonl"

    def counts(**kwargs):
        metrics = AgentTraceParser(str(trace), **kwargs).parse_trace()
        return metrics["steps"], metrics["in_tokens"], metrics["out_tokens"]

    for invalid_trace in (
        None,
        b'{"phase":"diagnosis","event":"result","claude_event":{"num_turns":42}}\n\xff{',
    ):
        if invalid_trace is not None:
            trace.write_bytes(invalid_trace)
        assert counts() == counts(phase_filter=SUBMISSION) == (1, 15, 8)
        assert counts(phase_filter=None) == (2, 30, 16)


_NESTED = b'{"choices":' + b"[" * 12500 + b"]" * 12500 + b"}"
_TRUNCATED = _sse(_MESSAGE_START)
_DELTA = _sse({"choices": [{"delta": {"content": "link"}, "finish_reason": None}]})
_DONE = b"data: [DONE]\n\n"
_PINGS = b"event: ping\ndata:\n\nevent: ping\ndata: keepalive\n\n"
_BAD_DELTA = _sse({"type": "content_block_delta", "delta": "invalid"})
_BAD_CHOICE = _sse({"choices": [None]})
_CHAT_USAGE = _sse(
    {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 4}}
)
_SSE_ERROR = _sse(
    _MESSAGE_START, {"type": "error", "error": {"type": "overloaded_error"}}
)
_NAMED_ERROR = b'event: error\r\ndata: {"message":\r\ndata: "overloaded"}\r\n\r\n'


@pytest.mark.parametrize(
    ("body", "status", "reported_input"),
    [
        pytest.param(_ANTHROPIC_REPLY, 429, 0, id="rate-limited"),
        pytest.param(_ANTHROPIC_REPLY, 503, 0, id="overloaded"),
        pytest.param(_SSE_ERROR, 200, 15, id="sse-error"),
        pytest.param(_ANTHROPIC_REPLY + _NAMED_ERROR, 200, 15, id="named-error"),
        pytest.param(_TRUNCATED, 200, 15, id="truncated-http"),
        pytest.param(_BAD_CHOICE, 200, 0, id="malformed-choice"),
        pytest.param(_ANTHROPIC_REPLY + _BAD_DELTA, 200, 15, id="late-bad-delta"),
        pytest.param(_CHAT_USAGE + _BAD_CHOICE, 200, 12, id="late-bad-choice"),
        pytest.param(_NESTED, 200, 0, id="deep-json"),
        pytest.param(b"data: " + _NESTED + b"\n\n", 200, 0, id="deep-sse"),
        pytest.param(b'{"choices":[', 200, 0, id="partial-json"),
        pytest.param(_DELTA, 200, 0, id="unfinished-chat"),
        pytest.param(_DELTA + b"data: true\n\n" + _DONE, 200, 0, id="bad-data"),
        pytest.param(_sse({"type": "ping"}), 200, 0, id="heartbeat-only"),
        pytest.param(_sse({"type": "response.completed"}), 200, 0, id="no-response"),
        pytest.param(
            _sse({"type": "response.output_text.delta", "delta": "partial"}),
            200,
            0,
            id="no-terminal",
        ),
        pytest.param(_sse({"type": "response.cancelled"}), 200, 0, id="cancelled"),
        pytest.param(
            _sse({"type": "response.completed", "response": {"status": "cancelled"}}),
            200,
            0,
            id="nested-cancellation",
        ),
    ],
)
def test_interrupted_generation_can_be_retried(
    log, upstream, body, status, reported_input
):
    broken = body == _TRUNCATED
    reply = (
        _stream(body, status=status, truncated=broken)
        if body.startswith(b"data:")
        else httpx.Response(200, content=body)
    )
    upstream.replies.extend([reply, _stream(_ANTHROPIC_REPLY)])
    with _proxy(upstream.url, log, broken_stream=broken) as proxy:
        result = proxy.post("/v1/messages", json={})
        if not broken:
            assert result.status_code == status and result.content == body
        failed = model_call_metrics(log.path)
        assert (failed["steps"], failed["in_tokens"]) == (0, reported_input)
        assert log.last_text(DIAGNOSIS, wait_sec=0) == ""
        assert proxy.post("/v1/messages", json={}).is_success
    assert len(upstream.requests) == 2
    failed_row, retry = _rows(log)
    assert not failed_row["completed"] and retry["completed"]
    assert failed_row["status"] == status
    assert model_call_metrics(log.path)["steps"] == 1


def test_upstream_client_error_uses_the_budget_and_provider_failures_do_not(
    log, upstream
):
    upstream.replies.extend(
        [
            _stream(_ANTHROPIC_REPLY, status=429),
            _stream(_ANTHROPIC_REPLY, status=503),
            _stream(_TRUNCATED, truncated=True),
            _stream(_ANTHROPIC_REPLY, status=400),
        ]
    )
    keys = iter(["t", None])

    def credential() -> str:
        if next(keys, "t") is None:
            raise RuntimeError("refresh failed")
        return "t"

    with _proxy(upstream.url, log, api_key=credential, broken_stream=True) as proxy:

        def send():
            return proxy.post("/v1/messages", json={}).status_code

        assert [send() for _ in range(3)] == [429, 502, 503]
        assert model_call_metrics(log.path)["in_tokens"] == 0
        send()  # 2xx stream that breaks off
        assert not log.exhausted.is_set()
        assert send() == 400
        assert send() == 400 and log.exhausted.is_set()
    rows = _rows(log)
    assert [row["status"] for row in rows] == [429, 502, 503, 200, 400, 400]
    assert not any(row["completed"] for row in rows)
    assert len(upstream.requests) == 4
    assert model_call_metrics(log.path)["steps"] == 0


def test_pending_slot_and_failed_refresh_keep_their_admission_phase(
    log, upstream: _Upstream
) -> None:
    waiting = threading.Event()
    release = threading.Event()

    def credential() -> str:
        if not waiting.is_set():
            waiting.set()
            if release.wait(5):
                raise RuntimeError("refresh failed")
        return "host-key"

    with (
        _proxy(upstream.url, log, api_key=credential) as proxy,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        pending = executor.submit(proxy.post, "/responses", json={})
        try:
            assert waiting.wait(5)
            log.set_phase(DIAGNOSIS)
            assert proxy.post("/responses", json={}).status_code == 429
            assert not log.exhausted.is_set()
            log.set_phase(SUBMISSION)
            assert proxy.post("/responses", json={}).is_success
        finally:
            release.set()
        assert pending.result(timeout=5).status_code == 502
        assert proxy.post("/responses", json={}).status_code == 400
    rows = sorted(_rows(log), key=lambda row: row["seq"])
    assert [(row["phase"], row["status"]) for row in rows] == [
        (DIAGNOSIS, 502),
        (DIAGNOSIS, 429),
        (SUBMISSION, 200),
        (SUBMISSION, 400),
    ]
    assert model_call_metrics(log.path, phase=SUBMISSION)["steps"] == 1


async def test_request_body_from_previous_phase_cannot_spend_submission_budget(
    log, upstream: _Upstream
) -> None:
    app = create_model_proxy_app(upstream.url, token="t", call_log=log)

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
    rows = _rows(log)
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
    log, monkeypatch, origin: str, stream: bool, adds_usage: bool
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
        return _stream(_CHAT_USAGE)

    def client(**kwargs):
        return async_client(transport=httpx.MockTransport(reply), **kwargs)

    monkeypatch.setattr("nika.agents.sandbox.model_proxy.httpx.AsyncClient", client)
    with _proxy(origin, log) as proxy:
        assert proxy.post("/chat/completions", json=request).is_success
    _assert_usage(log, steps=1, inputs=12 if stream else 10, outputs=4)
    assert json.loads(log.path.read_text())["request"] == request


def test_proxy_records_calls_and_enforces_the_phase_budget(
    tmp_path: Path, upstream: _Upstream
) -> None:
    log = ModelCallLog(tmp_path / "model_calls.jsonl", max_requests=2)
    request = {"model": "m", "messages": [{"role": "user", "content": "diagnose"}]}
    with _proxy(upstream.url, log) as proxy:

        def complete():
            return proxy.post("/v1/chat/completions", json=request)

        upstream.replies.append(httpx.Response(200, content=b"non-generation"))
        assert proxy.post("/v1/messages/count_tokens", json={}).is_success
        assert _rows(log)[0]["completed"] and not log.last_text(DIAGNOSIS, wait_sec=0)
        for _ in range(2):
            assert complete().json() == _CHAT
        assert complete().status_code == 400
        assert log.exhausted.is_set()
        assert log.last_text(DIAGNOSIS) == "link down"

        log.set_phase(SUBMISSION)
        assert not log.exhausted.is_set()
        upstream.replies.extend(httpx.Response(503, json=_CHAT) for _ in range(3))
        for _ in range(3):
            assert complete().status_code == 503
        for _ in range(2):
            assert complete().is_success

    rows = _rows(log)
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
    _assert_usage(log, steps=2, inputs=20, outputs=8)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"\xef\xbb\xbf" + _DELTA + _PINGS + _DONE, id="bom-done"),
        pytest.param(
            _DELTA + _sse({"choices": [{"finish_reason": "stop"}]}), id="finish-reason"
        ),
        pytest.param(_sse({"choices": [{"text": "link"}]}), id="compatible-eof"),
    ],
)
def test_chat_stream_endings(log, upstream, body):
    upstream.replies.append(_stream(body))
    with _proxy(upstream.url, log) as proxy:
        assert proxy.post("/chat/completions", json={}).content == body
    assert log.last_text(DIAGNOSIS, wait_sec=0) == "link"
    assert model_call_metrics(log.path)["steps"] == 1


@pytest.mark.parametrize(("outcome", "steps"), [("incomplete", 1), ("failed", 0)])
def test_responses_terminal_usage_with_no_sse_content_type(
    upstream, log, outcome: str, steps: int
) -> None:
    content = [{"type": "output_text", "text": "link"}]
    response = {
        "output": [{"type": "message", "content": content}],
        "usage": {"input_tokens": 12, "output_tokens": 3},
    }
    completed = {"type": f"response.{outcome}", "response": response}
    upstream.replies.append(httpx.Response(200, content=_sse(completed)))
    with _proxy(upstream.url, log) as proxy:
        assert proxy.post("/responses", json={"model": "m"}).is_success
    _assert_usage(log, steps=steps, inputs=12, outputs=3)
    assert log.last_text(DIAGNOSIS, wait_sec=0) == ("link" if steps else "")


def test_evaluator_prefers_the_host_records(tmp_path: Path, upstream) -> None:
    """The agent-written trace cannot raise or lower the scored counts."""
    trace = tmp_path / "messages.jsonl"
    trace.write_text(
        '{"timestamp":"2026-01-01T00:00:00+00:00","phase":"diagnosis","event":"llm_end"}\n'
        '{"timestamp":"2026-01-01T00:00:01+00:00","phase":"diagnosis","event":"tool_start"}\n'
    )
    log = ModelCallLog(tmp_path / "model_calls.jsonl")
    with _proxy(upstream.url, log) as proxy:
        for _ in range(3):
            assert proxy.post("/v1/chat/completions", json={}).is_success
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
    assert metrics["steps"] == 3
    assert (metrics["tool_calls"], metrics["tool_errors"]) == (2, 1)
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


def test_invalid_generations_leave_room_for_the_fixed_model(log, upstream):
    log.expected_model = "fixed"
    with _proxy(upstream.url, log) as proxy:
        wrong = proxy.post("/v1/responses", json={"model": "other"})
        assert wrong.status_code == 400 and "fixed run model" in wrong.text
        invalid = proxy.post("/v1/responses", content=_NESTED)
        assert invalid.status_code == 400 and "JSON object" in invalid.text
        assert not upstream.requests
        accepted = proxy.post("/v1/chat/completions", json={"model": "fixed"})
        assert accepted.status_code == 200
    assert [row["status"] for row in _rows(log)] == [400, 400, 200]


@pytest.mark.parametrize("expected_model", [None, "fixed"])
def test_context_compaction_uses_budget_and_async_routes_are_refused(
    log, upstream, expected_model
):
    log.expected_model = expected_model
    request = {"model": "fixed", "input": []}
    with _proxy(upstream.url, log) as proxy:
        for path in ("/v1/batches", "/v1/messages/batches", "/v1/responses"):
            blocked = proxy.post(path, json={"model": "fixed", "background": True})
            assert blocked.status_code == 400
        assert not upstream.requests
        metadata = proxy.post("/v1/messages/count_tokens", json={"model": "fixed"})
        assert metadata.status_code == 200
        assert proxy.post("/v1/responses/compact", json=request).status_code == 200
        assert proxy.post("/v1/responses", json=request).status_code == 400
        assert log.exhausted.is_set()
    counted = [r["llm_request"] for r in _rows(log)]
    assert counted == [False, False, True, False, True, True]
