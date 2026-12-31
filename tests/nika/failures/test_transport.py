"""HTTP readiness for sender resource contention."""

from unittest.mock import Mock, patch

import pytest

from nika.failures.endpoint_application import transport_helpers
from nika.failures.endpoint_application.transport import (
    SenderResourceContention,
    SenderResourceContentionParams,
)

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
