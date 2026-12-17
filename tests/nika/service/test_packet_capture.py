"""Packet capture unit, contract, lifecycle, and live e2e tests."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import MagicMock, patch

import pytest

from nika.mcp.gateway.access import TOOL_NODE_ARGUMENTS
from nika.mcp.registry import (
    DIAGNOSIS_PACKET_CAPTURE_SERVER,
    MCP_SERVER_SPECS,
    select_diagnosis_servers,
)
from nika.runtime.factory import runtime_for_session
from nika.service.containerlab.srl_api import srl_linux_intf
from nika.service.packet_capture import inspect
from nika.service.packet_capture import manager as capture_manager
from nika.service.packet_capture.artifact import read_meta, remote_meta_path
from nika.service.packet_capture.limits import (
    HARD_INSPECT_PAGE_SIZE,
    HARD_MAX_DURATION_SEC,
    HARD_MAX_PACKETS,
    clamp_inspect_limit,
    clamp_start_limits,
)
from nika.service.packet_capture.manager import CaptureManager
from nika.service.packet_capture.protocol_fields import extract_protocol_fields
from tests.support.integration_base import SharedSessionTestCase

# --- limits -----------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "duration,packets,page,expected",
    [
        (
            None,
            None,
            None,
            (HARD_MAX_DURATION_SEC, HARD_MAX_PACKETS, HARD_INSPECT_PAGE_SIZE),
        ),
        (10, 100, 10, (10, 100, 10)),
        (
            60,
            5000,
            100,
            (HARD_MAX_DURATION_SEC, HARD_MAX_PACKETS, HARD_INSPECT_PAGE_SIZE),
        ),
    ],
)
def test_capture_limits(duration, packets, page, expected):
    limits = clamp_start_limits(
        max_duration_sec=duration, max_packets=packets, max_bytes=None
    )
    assert (
        limits.max_duration_sec,
        limits.max_packets,
        clamp_inspect_limit(page),
    ) == expected


@pytest.mark.unit
def test_rejects_non_positive_duration():
    with pytest.raises(ValueError, match="max_duration_sec"):
        clamp_start_limits(max_duration_sec=0, max_packets=None, max_bytes=None)


def _packet(layers: dict) -> dict:
    return {"_source": {"layers": layers}}


@pytest.mark.unit
class TestProtocolFields:
    @pytest.mark.parametrize(
        "protocol,layer,expected",
        [
            (
                "dns",
                {
                    "Queries": {
                        "example.local: type A": {"dns.qry.name": "example.local"}
                    },
                    "dns.flags_tree": {"dns.flags.rcode": "3"},
                },
                {"qname": "example.local", "rcode": "3"},
            ),
            (
                "bgp",
                {
                    "BGP OPEN": {
                        "bgp.type": "1",
                        "bgp.open.myas": "23456",
                        "bgp.open.holdtime": "180",
                        "bgp.open.identifier": "10.0.0.1",
                        "Capabilities": {
                            "bgp.cap.4as": "4200000001",
                            "bgp.cap.type": "65",
                        },
                    }
                },
                {
                    "type": "1",
                    "asn": "4200000001",
                    "hold_time": "180",
                    "router_id": "10.0.0.1",
                    "capabilities": "65",
                },
            ),
            (
                "ospf",
                {
                    "Header": {
                        "ospf.msg": "1",
                        "ospf.area_id": "0.0.0.0",
                        "ospf.srcrouter": "10.0.0.1",
                    },
                    "Hello": {
                        "ospf.hello.hello_interval": "10",
                        "ospf.hello.router_dead_interval": "40",
                        "ospf.hello.active_neighbor": "10.0.0.2",
                    },
                },
                {
                    "msg_type": "1",
                    "area": "0.0.0.0",
                    "router_id": "10.0.0.1",
                    "hello_interval": "10",
                    "dead_interval": "40",
                    "neighbor": "10.0.0.2",
                },
            ),
            (
                "tls",
                [
                    {
                        "Record Layer": {
                            "tls.handshake": {
                                "tls.handshake.extensions_server_name": "example.local"
                            }
                        }
                    }
                ],
                {"sni": "example.local"},
            ),
        ],
    )
    def test_nested_tshark_protocol_trees(self, protocol, layer, expected) -> None:
        fields = extract_protocol_fields(protocol, _packet({protocol: layer}))
        for key, value in expected.items():
            assert fields[key] == value

    def test_tcp_fields(self) -> None:
        fields = extract_protocol_fields(
            "tcp",
            _packet(
                {
                    "frame": {"frame.number": ["1"], "frame.time": ["0.0"]},
                    "tcp": {
                        "tcp.srcport": ["1234"],
                        "tcp.dstport": ["80"],
                        "tcp.flags": ["0x018"],
                        "tcp.seq": ["1"],
                        "tcp.ack": ["2"],
                        "tcp.window_size_value": ["8192"],
                        "tcp.analysis.flags": ["1"],
                    },
                }
            ),
        )
        assert fields["src_port"] == "1234"
        assert fields["dst_port"] == "80"
        assert fields["flags"] == "0x018"

    def test_dns_fields(self) -> None:
        fields = extract_protocol_fields(
            "dns",
            _packet(
                {
                    "frame": {"frame.number": ["2"]},
                    "dns": {
                        "dns.qry.name": ["example.local"],
                        "dns.qry.type": ["1"],
                        "dns.flags.rcode": ["3"],
                        "dns.count.answers": ["0"],
                        "dns.flags.response": ["1"],
                    },
                }
            ),
        )
        assert fields["qname"] == "example.local"
        assert fields["rcode"] == "3"

    def test_bgp_fields(self) -> None:
        fields = extract_protocol_fields(
            "bgp",
            _packet(
                {
                    "frame": {"frame.number": ["3"]},
                    "bgp": {
                        "bgp.type": ["1"],
                        "bgp.open.myas": ["65001"],
                        "bgp.open.holdtime": ["180"],
                        "bgp.open.identifier": ["10.0.0.1"],
                    },
                }
            ),
        )
        assert fields["asn"] == "65001"
        assert fields["router_id"] == "10.0.0.1"

    def test_unknown_protocol_lists_layers(self) -> None:
        fields = extract_protocol_fields(
            "foo",
            _packet({"frame": {"frame.number": ["4"]}, "arp": {}, "ip": {}}),
        )
        assert "arp" in fields["layers"]
        assert "ip" in fields["layers"]


# --- inspect ----------------------------------------------------------------


@pytest.mark.unit
class TestInspectCapture:
    @pytest.mark.parametrize("offset", [0, 2, 4, 5])
    def test_expert_groups_paginate(self, offset):
        output = (
            Path(__file__).parents[2] / "fixtures/packet_capture/tshark_expert.txt"
        ).read_text()
        with patch.object(inspect, "_run_tshark", return_value=output) as run:
            result = inspect.inspect_capture(
                MagicMock(),
                "pc1",
                "/tmp/x",
                view="expert",
                display_filter="tcp",
                limit=2,
                offset=offset,
            )
        assert "expert,comment,tcp" in run.call_args.args[3]
        items = result["data"]["items"]
        assert result["total_available"] == 5
        assert result["offset"] == offset
        assert result["returned"] == len(items) == min(2, 5 - offset)
        assert result["truncated"] is (offset + 2 < 5)
        assert [item["severity"] for item in items] == (["note"] * 2 + ["chat"] * 3)[
            offset : offset + 2
        ]
        if offset == 4:
            assert items == [
                {
                    "frequency": 2,
                    "severity": "chat",
                    "group": "Sequence",
                    "protocol": "TCP",
                    "summary": "Connection finish (FIN)",
                }
            ]

    def test_expert_pages_past_old_cap_and_recognizes_warns(self):
        output = "Warns (201)\n" + "1   Sequence   TCP  Connection reset (RST)\n" * 201
        with patch.object(inspect, "_run_tshark", return_value=output):
            result = inspect.inspect_capture(
                MagicMock(), "pc1", "/tmp/x", view="expert", limit=999, offset=151
            )
        assert result["returned"] == HARD_INSPECT_PAGE_SIZE
        assert result["total_available"] == 201
        assert result["data"]["items"][0]["severity"] == "warning"

    @pytest.mark.parametrize("display_filter", [None, "ip.src == 192.0.2.1"])
    @pytest.mark.parametrize("offset", [0, 1, 2])
    def test_protocol_total_counts_the_same_filtered_packets(
        self, display_filter, offset
    ) -> None:
        expected_filter = (
            "http" if display_filter is None else f"({display_filter}) and http"
        )
        packets = [_packet({"http": {"http.request.method": "GET"}})] * 2

        def tshark(runtime, device, remote_path, args, **kwargs):
            assert args[args.index("-Y") + 1] == expected_filter
            return json.dumps(packets)

        with patch.object(inspect, "_run_tshark", side_effect=tshark):
            payload = inspect.inspect_capture(
                MagicMock(),
                "pc1",
                "/tmp/capture.pcapng",
                view="protocol",
                protocol="http",
                display_filter=display_filter,
                limit=1,
                offset=offset,
            )
        assert payload["total_available"] == 2
        assert payload["returned"] == (1 if offset < 2 else 0)
        assert payload["truncated"] is (offset == 0)

    def test_packets_view_reports_truncation(self) -> None:
        runtime = MagicMock()
        with patch.object(inspect, "_run_tshark") as mock_tshark:
            mock_tshark.side_effect = [
                "1\n",
                "1|0.0|14|Ethernet|||||",
            ]
            payload = inspect.inspect_capture(
                runtime,
                "pc1",
                "/tmp/capture-abc.pcapng",
                view="packets",
                limit=1,
                offset=0,
            )
        assert payload["view"] == "packets"
        assert payload["returned"] == 1
        assert payload["total_available"] == 1
        assert payload["truncated"] is False
        assert payload["data"]["packets"][0]["protocol"] == "Ethernet"

    def test_protocol_view_requires_protocol(self) -> None:
        runtime = MagicMock()
        with pytest.raises(ValueError, match="protocol is required"):
            inspect.inspect_capture(
                runtime,
                "pc1",
                "/tmp/capture-abc.pcapng",
                view="protocol",
            )

    def test_missing_tshark_raises(self) -> None:
        runtime = MagicMock()
        runtime.exec.return_value = ""
        with pytest.raises(inspect.TsharkNotFoundError):
            inspect.require_tshark(runtime, "pc1")

    def test_node_without_tshark_inspects_host_side(self) -> None:
        runtime = MagicMock()
        runtime.exec.return_value = ""
        with (
            patch.object(inspect, "_read_pcap", return_value=b"PCAP") as read,
            patch.object(inspect, "_host_tshark", return_value="1\n") as host,
        ):
            out = inspect._run_tshark(
                runtime, "s1", "/tmp/x.pcapng", ["-r", "/tmp/x.pcapng", "-Y", "ip"]
            )
        assert out == "1\n"
        read.assert_called_once_with(runtime, "s1", "/tmp/x.pcapng")
        assert host.call_args.args[0] == ["-r", "-", "-Y", "ip"]
        assert host.call_args.kwargs["stdin"] == b"PCAP"

    def test_node_with_tshark_runs_in_node(self) -> None:
        runtime = MagicMock()
        runtime.exec.side_effect = ["/usr/bin/tshark", "1\n__rc=0\n"]
        with patch.object(inspect, "_host_tshark") as host:
            inspect._run_tshark(runtime, "pc1", "/tmp/x", ["-r", "/tmp/x"])
        host.assert_not_called()
        assert "tshark -r /tmp/x" in runtime.exec.call_args.args[1]

    def test_tshark_filter_is_one_quoted_argument(self, tmp_path):
        tshark = tmp_path / "tshark"
        tshark.write_text('#!/bin/sh\necho "$4" >&2\nexit 2\n')
        tshark.chmod(0o755)
        runtime = SimpleNamespace(exec=_local_shell(tmp_path))
        expression = "tcp or '$(echo unexpected)'"
        with pytest.raises(RuntimeError, match="rc=2") as exc:
            inspect._run_tshark(
                runtime, "pc1", "/tmp/x", ["-r", "/tmp/x", "-Y", expression]
            )
        assert expression in str(exc.value)

    def test_host_tshark_fails_on_invalid_filter(self):
        failure = subprocess.CompletedProcess([], 2, b"", b"invalid filter")
        with (
            patch.object(subprocess, "run", return_value=failure),
            pytest.raises(RuntimeError, match="invalid filter"),
        ):
            inspect._host_tshark(["-r", "-", "-Y", "invalid filter"], stdin=b"pcap")

    @pytest.mark.parametrize("native", [False, True])
    def test_checksum_filters_enable_validation_on_both_decoders(self, native) -> None:
        import shlex

        runtime = MagicMock()
        with (
            patch.object(inspect, "has_tshark", return_value=native),
            patch.object(inspect, "_read_pcap", return_value=b"PCAP"),
            patch.object(inspect, "checked_exec", return_value="1\n") as execute,
            patch.object(inspect, "_host_tshark", return_value="1\n") as host,
        ):
            assert (
                inspect.count_packets(
                    runtime, "receiver", "/tmp/x", "tcp.checksum.status == 0"
                )
                == 1
            )
        args = (
            shlex.split(execute.call_args.args[2]) if native else host.call_args.args[0]
        )
        assert args[args.index("-o") + 1] == "tcp.check_checksum:TRUE"
        assert args[args.index("-Y") + 1] == "tcp.checksum.status == 0"

    def test_tshark_version_ignores_stderr_warning(self, tmp_path: Path) -> None:
        tshark = tmp_path / "tshark"
        tshark.write_text(
            "#!/bin/sh\n"
            'echo \'Running as user "root" and group "root".\' >&2\n'
            "echo 'TShark (Wireshark) 4.0.17'\n"
        )
        tshark.chmod(0o755)
        runtime = SimpleNamespace(exec=_local_shell(tmp_path))
        assert inspect.tshark_version(runtime, "node") == "TShark (Wireshark) 4.0.17"

    def test_summary_filters_each_statistics_tap(self) -> None:
        with (
            patch.object(inspect, "_run_tshark", return_value="") as run,
            patch.object(inspect, "tshark_version", return_value=None),
        ):
            inspect._inspect_summary(None, "node", "/tmp/a.pcap", "tcp.port == 443")
        taps = [
            args[args.index("-z") + 1]
            for args in (c.args[3] for c in run.call_args_list)
            if "-z" in args
        ]
        assert taps == [
            "io,phs,tcp.port == 443",
            "conv,ip,tcp.port == 443",
            "endpoints,ip,tcp.port == 443",
        ]

    @pytest.mark.parametrize(
        ("row", "frames", "size"),
        [
            ("1 814 bytes 1 1214 bytes 2 2028 bytes 0.0 1.0", 2, 2028),
            ("1 814 1 1214 2 2028 0.0 1.0", 2, 2028),
            ("10 12 kB 20 30 kB 30 42 kB 0.0 1.0", 30, 42000),
            ("10 12 kB 20 30 kB 30 0.00000002 TB 0.0 1.0", 30, 20000),
        ],
    )
    def test_ip_conversations_read_totals_and_units(self, row, frames, size) -> None:
        output = f"IPv4 Conversations\n10.0.0.1 <-> 10.0.0.2 {row}"
        assert inspect._parse_conversations(output) == [
            {
                "address_a": "10.0.0.1",
                "address_b": "10.0.0.2",
                "frames": frames,
                "bytes": size,
            }
        ]


@pytest.mark.unit
def test_ipv4_conversations_read_native_tshark_totals():
    output = (
        Path(__file__).resolve().parents[2]
        / "fixtures/packet_capture/tshark_ipv4_conversations.txt"
    ).read_text()
    assert inspect._parse_conversations(output) == [
        {
            "address_a": "192.0.2.1",
            "address_b": "192.0.2.2",
            "frames": 2,
            "bytes": 1516,
        }
    ]
    assert inspect._parse_conversations("IPv4 Conversations\nFilter:<No Filter>") == []


@pytest.mark.unit
@pytest.mark.parametrize("size", ["20 kB", "0.02 MB", "0.00000002 TB", "20000"])
def test_endpoint_bytes_keep_native_units(size):
    row = f"192.0.2.1 42 {size} 21 18000 21 1655"
    assert inspect._parse_endpoints(row) == [
        {"address": "192.0.2.1", "frames": 42, "bytes": 20000}
    ]


def _local_shell(bin_dir: Path):
    """Run node commands in a local shell with fake binaries first on PATH."""

    def execute(node, command, *, timeout=10):
        return subprocess.check_output(
            command,
            shell=True,
            cwd=bin_dir,
            text=True,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        )

    return execute


@pytest.mark.unit
@pytest.mark.parametrize(
    "mode", ["fail", "stall", "empty", "ready", "poll", "metadata"]
)
def test_capture_start_waits_for_writer(mode: str, tmp_path: Path, monkeypatch) -> None:
    # Keep the real launch and readiness loop. Only accelerate the stalled poll.
    if mode in {"stall", "empty"}:
        monkeypatch.setattr(
            "nika.service.packet_capture.capture_backend._START_POLLS", 2
        )
    writer = tmp_path / "writer"
    if mode == "poll":
        monkeypatch.setattr(
            "nika.service.packet_capture.capture_backend.detect_capture_backend",
            lambda *_: "tcpdump",
        )
    tool = tmp_path / ("tcpdump" if mode == "poll" else "dumpcap")
    tool.write_text(
        "#!/bin/sh\n"
        'while [ "$1" != -w ]; do shift; done\n'
        "echo $$ > writer\n"
        + {
            "fail": "echo 'invalid capture filter' >&2; exit 1\n",
            "stall": "exec sleep 30\n",
            "empty": ': > "$2"; exec sleep 30\n',
            "ready": 'printf "pcap-header" > "$2"\n',
            "poll": 'trap "" TERM; printf "pcap-header" > "$2"; exec sleep 30\n',
        }.get(mode, 'printf "pcap-header" > "$2"; exec sleep 30\n')
    )
    tool.chmod(0o755)
    shell = _local_shell(tmp_path)

    def execute(node, command, *, timeout=10):
        output = shell(
            node, command.replace("/tmp/capture-", "./capture-"), timeout=timeout
        )
        if mode == "poll" and output.strip() == "ready":
            raise TimeoutError("poll timed out")
        return output

    def write(node, path, content):
        (tmp_path / Path(path).name).write_text(content)
        return "disk full" if mode == "metadata" else ""

    manager = CaptureManager(
        runtime=SimpleNamespace(backend="kathara", exec=execute, write_file=write)
    )
    try:
        if mode == "ready":
            started = manager.start(device="node", interface="lo")
            assert started["status"] == "running"
            assert (
                tmp_path / f"capture-{started['capture_id']}.pcapng"
            ).read_bytes() == b"pcap-header"
        else:
            error, message = {
                "poll": (TimeoutError, "poll timed out"),
                "metadata": (RuntimeError, "disk full"),
                "fail": (RuntimeError, "invalid capture filter"),
                "stall": (RuntimeError, "Failed to start capture"),
                "empty": (RuntimeError, "Failed to start capture"),
            }[mode]
            with pytest.raises(error, match=message):
                manager.start(device="node", interface="lo")
            assert writer.exists()
            assert not list(tmp_path.glob("capture-*"))
    finally:
        if writer.exists():
            pid = int(writer.read_text())
            try:
                if Path(f"/proc/{pid}/cwd").samefile(tmp_path):
                    os.kill(pid, signal.SIGKILL)
                    if mode != "ready":
                        pytest.fail("capture writer still running")
            except (FileNotFoundError, ProcessLookupError):
                pass


@pytest.mark.unit
def test_packet_capture_is_available_for_diagnosis():
    servers = select_diagnosis_servers("simple_bgp", backend="kathara")
    assert servers[1] == DIAGNOSIS_PACKET_CAPTURE_SERVER
    assert "kathara_frr_mcp_server" not in servers
    assert DIAGNOSIS_PACKET_CAPTURE_SERVER in MCP_SERVER_SPECS
    assert TOOL_NODE_ARGUMENTS["packet_capture_start"] == ("device",)


class FakeRuntime:
    backend = "kathara"
    remove_error = ""

    def __init__(self, *, size="11", count="2") -> None:
        self.size, self.count = size, count
        self.commands: list[tuple[str, str]] = []
        self.files: dict[tuple[str, str], str] = {}
        self.nodes: list[str] = ["client1", "client2", "router1"]

    def list_nodes(self) -> list[str]:
        return list(self.nodes)

    def write_file(self, node: str, path: str, content: str) -> str:
        self.files[(node, path)] = content
        return ""

    def exec(self, node: str, command: str, timeout: float = 10) -> str:
        self.commands.append((node, command))
        if "command -v dumpcap" in command:
            return ""
        if "command -v tcpdump" in command:
            return "/usr/bin/tcpdump"
        if "command -v tshark" in command:
            return "/usr/bin/tshark"
        if "tshark -v" in command:
            return "TShark 4.0.0"
        if command.startswith("cat /tmp/capture-") and ".meta.json" in command:
            path = command[len("cat ") :].strip()
            return self.files.get((node, path), "")
        if "test -f" in command and "echo yes" in command:
            # test -f <path> && echo yes || echo no
            parts = command.split()
            path = parts[2] if len(parts) > 2 else ""
            return (
                "yes"
                if (node, path) in self.files or path.endswith(".pcapng")
                else "no"
            )
        if "echo ready" in command:
            return "ready"
        if "rm -f " in command:
            return self.remove_error
        if "wc -c <" in command:
            return self.size
        if "tcpdump -r" in command and "wc -l" in command:
            return self.count
        return ""


@pytest.mark.unit
class TestCaptureLifecycle:
    def test_zero_packets_still_has_a_valid_capture_file(self) -> None:
        manager = CaptureManager(runtime=FakeRuntime(size="24", count="0"))
        capture_id = manager.start(device="client1", interface="eth0")["capture_id"]
        stopped = manager.stop(capture_id)
        assert stopped["packet_count"] == 0
        assert stopped["captured_bytes"] == 24
        assert stopped["artifact"]["remote_path"]

    def test_missing_output_is_failed_not_an_empty_artifact(self) -> None:
        runtime = FakeRuntime(size="missing")
        manager = CaptureManager(runtime=runtime)
        capture_id = manager.start(device="client1", interface="eth0")["capture_id"]
        with pytest.raises(FileNotFoundError, match="no file"):
            manager.stop(capture_id)
        assert read_meta(runtime, capture_id)["status"] == "failed"
        with pytest.raises(RuntimeError, match="failed"):
            manager.stop(capture_id)
        with pytest.raises(RuntimeError, match="failed"):
            manager.inspect(capture_id, view="summary")

    def test_concurrent_captures_have_distinct_ids(self) -> None:
        runtime = FakeRuntime()
        manager = CaptureManager(runtime=runtime)

        first = manager.start(device="client1", interface="eth0")
        second = manager.start(
            device="client2", interface="eth1", capture_filter="icmp"
        )

        assert first["capture_id"] != second["capture_id"]
        assert first["status"] == "running"
        assert read_meta(runtime, first["capture_id"])["device"] == "client1"
        with pytest.raises(RuntimeError, match="not stopped"):
            manager.inspect(first["capture_id"], view="summary")

    def test_stop_persists_meta_on_node_only_after_success(
        self, tmp_path: Path
    ) -> None:
        runtime = FakeRuntime()
        manager = CaptureManager(runtime=runtime)
        started = manager.start(device="router1", interface="eth0")
        capture_id = started["capture_id"]

        with (
            patch.object(runtime, "remove_error", "[TIMEOUT] Command timed out"),
            pytest.raises(RuntimeError, match="timed out"),
        ):
            manager.stop(capture_id)
        assert read_meta(runtime, capture_id)["status"] == "running"
        stopped = manager.stop(capture_id)

        assert stopped["packet_count"] == 2
        assert stopped["captured_bytes"] == 11
        assert stopped["artifact"]["device"] == "router1"
        assert stopped["artifact"]["remote_path"] == f"/tmp/capture-{capture_id}.pcapng"
        assert stopped["artifact"]["tshark_version"] == "TShark 4.0.0"
        meta = read_meta(runtime, capture_id)
        assert meta["status"] == "stopped"
        assert meta["remote_path"] == f"/tmp/capture-{capture_id}.pcapng"
        assert (
            "router1",
            remote_meta_path(capture_id),
        ) in runtime.files
        assert not (tmp_path / "packet_captures").exists()

    def test_stop_without_tshark_still_stops(self) -> None:
        runtime = FakeRuntime()
        manager = CaptureManager(runtime=runtime)
        capture_id = manager.start(device="router1", interface="eth0")["capture_id"]
        with patch.object(
            capture_manager,
            "tshark_version",
            side_effect=RuntimeError("no tshark image"),
        ):
            stopped = manager.stop(capture_id)
        assert stopped["artifact"]["tshark_version"] is None
        assert read_meta(runtime, capture_id)["status"] == "stopped"

    def test_missing_interface_fails_before_capture(self) -> None:
        class _NoSuchIface(FakeRuntime):
            def exec(self, node: str, command: str, timeout: float = 10) -> str:
                if command.startswith("[ -e /sys/class/net/"):
                    self.commands.append((node, command))
                    return "missing"
                if command.startswith("ls /sys/class/net"):
                    return "lo\neth0\n"
                return super().exec(node, command, timeout)

        runtime = _NoSuchIface()
        with pytest.raises(ValueError, match=r"'eth9'.*Available interfaces: lo, eth0"):
            CaptureManager(runtime=runtime).start(device="client1", interface="eth9")
        assert not any("nohup" in command for _node, command in runtime.commands)

    @pytest.mark.parametrize("bad_id", ["../etc/passwd", "short", "A" * 32, "g" * 32])
    def test_rejects_invalid_capture_id(self, bad_id: str) -> None:
        runtime = FakeRuntime()
        manager = CaptureManager(runtime=runtime)
        with pytest.raises(ValueError, match="Invalid capture_id"):
            read_meta(runtime, bad_id)
        with pytest.raises(ValueError, match="Invalid capture_id"):
            manager.stop(bad_id)
        with pytest.raises(ValueError, match="Invalid capture_id"):
            manager.inspect(bad_id, view="summary")

    def test_rejects_forged_cross_node_device_in_meta(self) -> None:
        runtime = FakeRuntime()
        manager = CaptureManager(runtime=runtime)
        capture_id = manager.start(device="client1", interface="eth0")["capture_id"]
        meta_path = remote_meta_path(capture_id)
        forged = json.loads(runtime.files[("client1", meta_path)])
        forged["device"] = "router1"
        runtime.files[("client1", meta_path)] = json.dumps(forged)
        with pytest.raises(ValueError, match="does not match capture"):
            read_meta(runtime, capture_id)
        with pytest.raises(ValueError, match="does not match capture"):
            manager.stop(capture_id)

    def test_stop_and_inspect_ignore_forged_paths_in_meta(self) -> None:
        runtime = FakeRuntime(size="24", count="0")
        manager = CaptureManager(runtime=runtime)
        capture_id = manager.start(device="client1", interface="eth0")["capture_id"]
        meta_path = remote_meta_path(capture_id)
        forged = json.loads(runtime.files[("client1", meta_path)])
        forged["pid_path"] = "/etc/passwd"
        forged["remote_path"] = "/etc/shadow"
        runtime.files[("client1", meta_path)] = json.dumps(forged)

        stopped = manager.stop(capture_id)
        expected_remote = f"/tmp/capture-{capture_id}.pcapng"
        assert stopped["artifact"]["remote_path"] == expected_remote
        assert not any(
            "/etc/passwd" in cmd or "/etc/shadow" in cmd for _, cmd in runtime.commands
        )

        # Even if metadata is tampered again after stop, inspect uses canonical remote_path.
        forged2 = json.loads(runtime.files[("client1", meta_path)])
        forged2["remote_path"] = "/etc/shadow"
        runtime.files[("client1", meta_path)] = json.dumps(forged2)
        seen_paths: list[str] = []

        def fake_inspect(_rt, _dev, rpath, **_kw):
            seen_paths.append(rpath)
            return {"view": "summary", "data": {}}

        with patch.object(capture_manager, "inspect_capture", side_effect=fake_inspect):
            manager.inspect(capture_id, view="summary")
        assert seen_paths == [expected_remote]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "device"),
    [
        ("ethernet-1/3", "e1-3"),
        ("ethernet-1/3.0", "e1-3"),
        ("e1-3", "e1-3"),
        ("e1-3.0", "e1-3"),
        ("eth2", "e1-3"),
        ("mgmt0", "mgmt0"),
        ("any", "any"),
    ],
)
def test_srl_names_map_to_default_netns_port(name: str, device: str) -> None:
    assert srl_linux_intf(name) == device


@pytest.mark.unit
@pytest.mark.parametrize(
    ("sonic", "name", "device"),
    [
        (True, "Ethernet0", "eth1"),
        (True, "Ethernet8", "eth3"),
        (True, "eth2", "eth2"),
        (False, "Ethernet0", "Ethernet0"),
    ],
)
def test_sonic_ports_map_to_container_data_interface(
    sonic: bool, name: str, device: str
) -> None:
    from nika.service.packet_capture.capture_backend import capture_device

    runtime = MagicMock(backend="containerlab")
    runtime.uses_srl_router.return_value = False
    runtime.exec.side_effect = lambda node, command, timeout=None: (
        "sonic" if "sonic-cfggen" in command and sonic else ""
    )
    assert capture_device(runtime, "leaf1", name) == device


# --- live e2e ---------------------------------------------------------------


@pytest.mark.e2e
@pytest.mark.usefixtures("docker_daemon")
class PacketCaptureLiveE2ETest(SharedSessionTestCase):
    """Exercise CaptureManager against a real Kathara simple_bgp lab."""

    SCENARIO = "simple_bgp"
    ENV_RUN_ARGS: ClassVar[list[str]] = []
    CAPTURE_HOST = "pc1"
    CAPTURE_IFACE = "eth0"
    PING_TARGET = "195.11.14.1"

    def _manager(self) -> CaptureManager:
        row = self._session_row(self.session_id)
        runtime = runtime_for_session(row)
        return CaptureManager(runtime=runtime)

    def _runtime(self):
        return runtime_for_session(self._session_row(self.session_id))

    @pytest.mark.parametrize("capture_backend", [None, "tcpdump"])
    def test_start_ping_stop_inspect_workflow(
        self, capture_backend, monkeypatch
    ) -> None:
        manager = self._manager()
        session_dir = Path(self._session_row(self.session_id)["session_dir"])
        runtime = self._runtime()

        assert self.CAPTURE_HOST in runtime.list_nodes()
        tools = runtime.exec(
            self.CAPTURE_HOST,
            "command -v tcpdump; command -v dumpcap || true; command -v tshark || true",
            timeout=10,
        )
        assert "tcpdump" in tools or "dumpcap" in tools, tools
        assert "tshark" in tools, tools

        if capture_backend:
            if capture_backend not in tools:
                pytest.skip(f"{capture_backend} is unavailable on the host")
            monkeypatch.setattr(
                "nika.service.packet_capture.capture_backend.detect_capture_backend",
                lambda *_: capture_backend,
            )

        def interface_mode():
            link = json.loads(
                runtime.exec(
                    self.CAPTURE_HOST,
                    f"ip -j -d link show dev {self.CAPTURE_IFACE}",
                )
            )[0]
            return {key: link.get(key) for key in ("flags", "promiscuity", "allmulti")}

        before_capture = interface_mode()
        started = manager.start(
            device=self.CAPTURE_HOST,
            interface=self.CAPTURE_IFACE,
            capture_filter="icmp",
            max_duration_sec=20,
            max_packets=200,
        )
        capture_id = started["capture_id"]
        assert started["status"] == "running"

        time.sleep(1.0)
        assert interface_mode() == before_capture
        ping_out = runtime.exec(
            self.CAPTURE_HOST,
            f"ping -c 4 -W 2 {self.PING_TARGET}",
            timeout=20,
        )
        assert "bytes from" in ping_out or "icmp_seq" in ping_out.lower(), ping_out

        stopped = manager.stop(capture_id)
        assert interface_mode() == before_capture
        assert stopped["packet_count"] >= 1, stopped
        assert stopped["captured_bytes"] > 0, stopped
        assert stopped["artifact"]["device"] == self.CAPTURE_HOST
        assert stopped["artifact"]["remote_path"] == f"/tmp/capture-{capture_id}.pcapng"

        meta = read_meta(runtime, capture_id)
        assert meta["status"] == "stopped"
        assert meta["device"] == self.CAPTURE_HOST
        assert meta["remote_path"] == f"/tmp/capture-{capture_id}.pcapng"
        assert "ground_truth" not in json.dumps(meta)
        assert not (session_dir / "packet_captures").exists()
        remote_meta = runtime.exec(
            self.CAPTURE_HOST,
            f"test -f /tmp/capture-{capture_id}.meta.json && echo yes",
            timeout=5,
        ).strip()
        assert remote_meta == "yes"

        inspected = manager.inspect(
            capture_id,
            view="packets",
            display_filter="icmp",
            limit=10,
            offset=0,
        )
        assert inspected["returned"] >= 1
        packets = inspected["data"]["packets"]
        joined = " ".join(
            f"{row.get('protocol', '')} {row.get('info', '')}" for row in packets
        ).lower()
        assert "icmp" in joined, inspected

        summary = manager.inspect(capture_id, view="summary")
        assert "protocols" in summary["data"]
        assert stopped["artifact"]["tshark_version"].startswith("TShark"), stopped
        conversations = summary["data"]["conversations"]
        assert any(
            self.PING_TARGET in (row["address_a"], row["address_b"])
            and row["frames"] >= 2
            and row["bytes"] > 0
            for row in conversations
        ), conversations
        filtered = manager.inspect(
            capture_id, view="summary", display_filter="ip.addr == 192.0.2.99"
        )
        assert filtered["data"]["conversations"] == [], filtered

        assert not (session_dir / "packet_captures").exists()

    def test_concurrent_captures_on_two_hosts(self) -> None:
        manager = self._manager()
        runtime = self._runtime()

        first = manager.start(
            device="pc1",
            interface="eth0",
            capture_filter="icmp",
            max_duration_sec=15,
            max_packets=100,
        )
        second = manager.start(
            device="pc2",
            interface="eth0",
            capture_filter="icmp",
            max_duration_sec=15,
            max_packets=100,
        )
        assert first["capture_id"] != second["capture_id"]

        time.sleep(0.8)
        runtime.exec("pc1", f"ping -c 2 -W 2 {self.PING_TARGET}", timeout=15)
        runtime.exec("pc2", "ping -c 2 -W 2 200.1.1.1", timeout=15)

        stop_a = manager.stop(first["capture_id"])
        stop_b = manager.stop(second["capture_id"])
        assert stop_a["packet_count"] >= 1, stop_a
        assert stop_b["packet_count"] >= 1, stop_b
        assert stop_a["artifact"]["remote_path"].startswith("/tmp/capture-")
        assert stop_b["artifact"]["remote_path"].startswith("/tmp/capture-")

    def test_all_inspect_views_and_container_pcap_persistence(self) -> None:
        """Verify pcap stays on the node and every inspect view works in Docker."""
        manager = self._manager()
        runtime = self._runtime()
        session_dir = Path(self._session_row(self.session_id)["session_dir"])

        started = manager.start(
            device=self.CAPTURE_HOST,
            interface=self.CAPTURE_IFACE,
            capture_filter="icmp",
            max_duration_sec=15,
            max_packets=100,
        )
        capture_id = started["capture_id"]

        time.sleep(0.5)
        runtime.exec(
            self.CAPTURE_HOST,
            f"ping -c 3 -W 2 {self.PING_TARGET}",
            timeout=15,
        )

        stopped = manager.stop(capture_id)
        remote_path = stopped["artifact"]["remote_path"]
        assert stopped["packet_count"] >= 1, stopped

        exists = runtime.exec(
            self.CAPTURE_HOST,
            f"test -f {remote_path} && wc -c < {remote_path}",
            timeout=10,
        )
        size = int(exists.strip().splitlines()[-1])
        assert size > 0, exists
        assert size == stopped["captured_bytes"], (size, stopped)
        assert not (session_dir / "packet_captures").exists()

        protocol = manager.inspect(
            capture_id,
            view="protocol",
            protocol="icmp",
            limit=10,
        )
        assert protocol["returned"] >= 1, protocol
        assert protocol["data"]["protocol"] == "icmp"

        expert = manager.inspect(capture_id, view="expert")
        assert "items" in expert["data"]

        missing = manager.inspect(
            capture_id,
            view="packets",
            display_filter="icmp and frame.number > 99999",
            limit=10,
        )
        assert missing["returned"] == 0
        assert missing["total_available"] == 0
        assert not (session_dir / "packet_captures").exists()
