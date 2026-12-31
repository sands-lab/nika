"""HTTP readiness, small-object priority, and probe retries for sender contention."""

from __future__ import annotations

import re
import socket
import threading
import time
import urllib.request
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from nika.failures.endpoint_application import transport_helpers, transport_probes
from nika.failures.endpoint_application.transport import (
    SenderResourceContention,
    SenderResourceContentionParams,
)
from nika.probes.network import HttpDownloadStats, PingStats

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("status", ["200", "206", "503"])
def test_sender_waits_for_probe_object_on_configured_port(status: str) -> None:
    sender = SenderResourceContention(None)
    params = SenderResourceContentionParams(
        host_name="web", large_url="http://web:8080/large.bin"
    )
    runtime = Mock()
    sender.runtime = runtime
    probes = []

    def execute(host, command, *, timeout):
        assert host == "web"
        if command.startswith("nohup"):
            assert " 8080 " in command
            return "START:42"
        if command.startswith("curl"):
            assert "http://127.0.0.1:8080/small.bin" in command
            probes.append(command)
            return "000" if len(probes) == 1 else status
        if command.startswith("echo LOG"):
            return "bind failed"
        return ""

    runtime.exec.side_effect = execute
    with patch.object(transport_helpers, "time") as clock:
        clock.time.side_effect = [0, 1, 89, 91]
        if status == "503":
            with pytest.raises(RuntimeError, match="web.*503.*START:42.*bind failed"):
                sender._ensure_http_objects(params)
        else:
            sender._ensure_http_objects(params)
    assert len(probes) == 2


def test_static_httpd_template_is_leak_free_and_prioritizes_small_objects(
    tmp_path,
) -> None:
    src = transport_helpers._CPU_HTTP_SERVER_SRC
    leak_re = re.compile(
        r"nika|(^|[^a-z])inject|(^|[^a-z])fault|stress-ng|bitflip|drop_all|"
        r"(^|[^a-z])chaos|contention",
        re.IGNORECASE,
    )
    assert leak_re.search(src) is None
    compile(src, "static-httpd.py", "exec")

    (tmp_path / "small.bin").write_bytes(b"s" * 16_384)
    (tmp_path / "large.bin").write_bytes(b"l" * (1024 * 1024))

    ns: dict[str, object] = {}
    exec(src, ns)
    ns["DOCROOT"] = str(tmp_path)
    server = ns["_Server"](("127.0.0.1", 0), ns["Handler"])  # type: ignore[operator]
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Start a large request, then immediately drop it while fetching small.bin.
        bulk = socket.create_connection(("127.0.0.1", port), timeout=5)
        bulk.sendall(b"GET /large.bin HTTP/1.1\r\nHost: localhost\r\n\r\n")
        assert b"200 OK" in bulk.recv(256)

        t0 = time.monotonic()
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/small.bin", timeout=5
        ) as resp:
            assert resp.status == 200
            assert len(resp.read()) == 16_384
        assert time.monotonic() - t0 < 2.0

        bulk.close()
        deadline = time.monotonic() + 2.0
        while ns["_ACTIVE_SMALL"] != 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ns["_ACTIVE_SMALL"] == 0

        # Verify a full large.bin download completes cleanly without truncation.
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/large.bin", timeout=30
        ) as resp:
            assert resp.status == 200
            assert len(resp.read()) == 1024 * 1024
        assert ns["_ACTIVE_SMALL"] == 0
    finally:
        server.shutdown()
        server.server_close()


def test_sender_contention_retries_transient_small_probe_and_records_timing(
    monkeypatch,
) -> None:
    failure = SimpleNamespace(
        root_cause_name="sender_resource_contention",
        runtime=object(),
        _baseline_throughput_bps=1_000_000.0,
        _baseline_time_s=8.0,
        _baseline_rtt_ms=0.5,
        measure_fault_degradation=lambda _params: (10_000.0, 180.0, 180),
    )
    params = SenderResourceContentionParams(
        host_name="web_1",
        client_host="client_2_1",
        dst_ip="10.0.1.11",
        small_url="http://10.0.1.11/small.bin",
        large_url="http://10.0.1.11/large.bin",
    )
    monkeypatch.setattr(
        transport_probes,
        "ping_stats",
        lambda *_a, **_kw: PingStats(10, 10, 0.0, 0.4, 0.1, ""),
    )
    attempts = [
        HttpDownloadStats(False, "000", 60.0, 0.0, None, "000 60 0 28", 28),
        HttpDownloadStats(
            True, "200", 1.25, 16_384.0, 104_857.6, "200 1.25 16384 0", 0
        ),
    ]
    calls = []

    def fake_download(_rt, host, url, **kw):
        calls.append((host, url, kw))
        return attempts.pop(0)

    monkeypatch.setattr(transport_probes, "http_download_stats", fake_download)
    ok, payload = transport_probes.sender_contention(failure, params)
    assert ok is True
    assert len(calls) == 2
    assert calls[0][2]["max_time_sec"] == 60
    assert calls[0][2]["connect_timeout_sec"] == 20
    assert payload["details"]["small_http_ok"] is True
    assert payload["details"]["small_time_s"] == 1.25
    assert payload["details"]["small_http_code"] == "200"
