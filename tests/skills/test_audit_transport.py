"""Review transport contracts for HTTP completions, streams and CLI workers."""

import json
from pathlib import Path

import httpx
import pytest

from nika.audit import scan
from nika.audit.scan import ScanConfig

pytestmark = pytest.mark.unit


@pytest.fixture
def review_chat(monkeypatch):
    monkeypatch.setattr(scan, "_NO_STREAM", set())

    def request(handle, *, retries=0, timeout=900, thinking=True):
        cfg = ScanConfig(
            "http://test", "test", thinking=thinking, retries=retries, timeout=timeout
        )
        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            return scan.chat(client, cfg, "system", "packet")

    return request


@pytest.mark.parametrize(
    "stream_end", ["complete", "eof", "disconnect", "conflict", "late-content"]
)
def test_reasoning_stream_collects_answer_and_usage_but_rejects_partial_stream(
    review_chat, stream_end
):
    requests = []
    events = [
        {"choices": [{"delta": {"reasoning_content": "internal analysis"}}]},
        {"choices": [{"delta": {"content": '{"verdict":'}}]},
        {"choices": [{"delta": {"content": '"real"}'}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 11}},
        {"choices": [], "usage": {"completion_tokens": 7}},
    ]
    if stream_end == "conflict":
        events[2]["choices"][0]["finish_reason"] = "length"
        events.append({"choices": [{"finish_reason": "stop"}]})
    if stream_end == "late-content":
        events.append({"choices": [{"delta": {"content": "late"}}]})
    wire = "".join("data: " + json.dumps(x) + "\n\n" for x in events)
    if stream_end not in {"eof", "disconnect"}:
        wire += "data: [DONE]\n\n"

    def handle(request):
        requests.append(json.loads(request.content))
        if stream_end == "disconnect":

            class Disconnected(httpx.SyncByteStream):
                def __iter__(self):
                    yield wire.encode()
                    raise httpx.RemoteProtocolError("gateway disconnected")

            return httpx.Response(200, stream=Disconnected())
        return httpx.Response(
            200, content=wire, headers={"content-type": "text/event-stream"}
        )

    result = review_chat(handle, retries=2)
    assert requests[0]["stream"] is True
    assert requests[0]["chat_template_kwargs"]["enable_thinking"] is True
    if stream_end != "complete":
        assert result["error"] and "content" not in result
    else:
        assert result["content"] == '{"verdict":"real"}' and result["finish"] == "stop"
        assert result["prompt_tokens"] == 11 and result["completion_tokens"] == 7
    assert result["http_attempts"] == len(requests) == 1


def test_streaming_fallback_preserves_compatible_endpoints_and_counts_requests(
    monkeypatch, review_chat
):
    modes = []
    monkeypatch.setenv("OPENAI_API_KEY", "audit-test-token")

    def handle(request):
        assert request.headers["Authorization"] == "Bearer audit-test-token"
        payload = json.loads(request.content)
        modes.append(payload.get("stream", False))
        if payload.get("stream"):
            return httpx.Response(
                400, json={"error": {"message": "stream_options is unsupported"}}
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "answer"}, "finish_reason": "stop"}]
            },
        )

    first = review_chat(handle)
    second = review_chat(handle)
    assert first["content"] == second["content"] == "answer"
    assert first["http_attempts"] == 2 and second["http_attempts"] == 1
    assert modes == [True, False, False]


def test_streaming_checks_deadline_and_closes_the_response(monkeypatch, review_chat):
    clock, closed = [0.0], []
    monkeypatch.setattr(scan.time, "monotonic", lambda: clock[0])

    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            clock[0] = 6.0
            yield b'data: {"choices":[]}\n\n'

        def close(self):
            closed.append(True)

    def handle(request):
        return httpx.Response(200, stream=Stream())

    result = review_chat(handle, timeout=5)
    assert result["error"] and result["http_attempts"] == 1 and closed


@pytest.mark.parametrize("server_delay", [0.1, 5.1])
def test_http_retries_share_one_wall_time_budget(
    monkeypatch, review_chat, server_delay
):
    clock = [0.0]
    attempts = []
    monkeypatch.setattr(scan.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        scan.time, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay)
    )

    def handle(request):
        attempts.append(request.extensions["timeout"]["read"])
        clock[0] += server_delay
        if len(attempts) == 1:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": '{"findings":[]}'}, "finish_reason": "stop"}
                ],
                "usage": {},
            },
        )

    result = review_chat(handle, timeout=5, retries=8, thinking=False)
    if server_delay > 5:
        assert len(attempts) == 1 and "deadline" in result["error"]
    else:
        assert len(attempts) == 2 and not result.get("error")
        assert attempts[1] < attempts[0]
    assert result["http_attempts"] == len(attempts)


def test_cli_reviewer_isolates_calls_and_terminates_children(tmp_path):
    import os
    import signal
    import sys
    import time

    from nika.audit.scan import _cli_chat

    command = (
        sys.executable,
        "-c",
        "from pathlib import Path; import json; p=Path('state'); print(json.dumps({'findings': [], 'cwd': str(Path.cwd()), 'previous': p.exists()})); p.touch()",
    )
    cfg = ScanConfig(base_url="", model="local", command=command)
    replies = [
        json.loads(_cli_chat(cfg, "system", "packet")["content"]) for _ in range(2)
    ]
    assert all(not reply["previous"] for reply in replies)
    assert replies[0]["cwd"] != replies[1]["cwd"]
    assert all(not Path(reply["cwd"]).exists() for reply in replies)

    pids = tmp_path / "pids.json"
    script = "import json,os,subprocess,sys,time; child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); open(sys.argv[1],'w').write(json.dumps([os.getpid(),child.pid])); time.sleep(30)"
    cfg.command = (sys.executable, "-c", script, str(pids))
    cfg.timeout = 2
    cfg.retries = 8
    try:
        result = _cli_chat(cfg, "system", "packet")
        assert result["error"] == "reviewer timeout"
        parent, child = json.loads(pids.read_text())
        assert not Path(f"/proc/{parent}").exists()
        status = Path(f"/proc/{child}/stat")
        # SIGKILL targets the whole process group. A grandchild may still
        # be exiting when the direct child has already been reaped.
        deadline = time.monotonic() + 1
        while True:
            try:
                state = status.read_text().split()[2]
            except (FileNotFoundError, ProcessLookupError):
                break
            if state in {"Z", "X"}:
                break
            assert time.monotonic() < deadline, f"reviewer child still in state {state}"
            time.sleep(0.01)
    finally:
        if pids.exists():
            parent, _ = json.loads(pids.read_text())
            try:
                os.killpg(parent, signal.SIGKILL)
            except ProcessLookupError:
                pass
