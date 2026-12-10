"""Packet capture unit, contract, lifecycle, and live e2e tests."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import MagicMock, patch

import pytest

from nika.runtime.factory import runtime_for_session
from nika.mcp.gateway.access import TOOL_NODE_ARGUMENTS
from nika.mcp.registry import (
    DIAGNOSIS_PACKET_CAPTURE_SERVER,
    MCP_SERVER_SPECS,
    select_diagnosis_servers,
)
from nika.service.packet_capture import inspect
from nika.service.packet_capture.artifact import read_meta, remote_meta_path
from nika.service.packet_capture.limits import (
    HARD_INSPECT_PAGE_SIZE,
    HARD_MAX_DURATION_SEC,
    HARD_MAX_PACKETS,
    clamp_inspect_limit,
    clamp_start_limits,
)
from nika.service.packet_capture.capture_backend import start_capture
from nika.service.packet_capture.manager import CaptureManager
from nika.service.packet_capture.models import CaptureLimits
from nika.service.packet_capture.protocol_fields import extract_protocol_fields
from nika.service.containerlab.srl_api import srl_linux_intf
from tests.support.integration_base import SharedSessionTestCase
from tests.support.prerequisites import docker_available


# --- limits -----------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("version", ["TShark (Wireshark) 4.0.17", ""])
def test_tshark_version_excludes_stderr_warning(tmp_path, version):
    binary = tmp_path / "tshark"
    binary.write_text(
        "#!/bin/sh\n"
        "echo 'Running as user root. This could be dangerous.' >&2\n"
        f"echo '{version}'\n"
    )
    binary.chmod(0o755)

    class Runtime:
        def exec(self, device, command, **kwargs):
            return subprocess.run(
                command,
                shell=True,
                capture_output=True,
                text=True,
                check=True,
                env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
            ).stdout

    assert inspect.tshark_version(Runtime(), "node") == (version or None)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("protocol", "display_filter", "expected_filter", "offset", "total"),
    [
        ("tcp", None, "tcp", 0, 4),
        ("tcp", "ip.src == 192.0.2.1", "(ip.src == 192.0.2.1) and tcp", 0, 2),
        ("dns", None, "dns", 0, 0),
        ("tcp", None, "tcp", 4, 4),
    ],
)
def test_protocol_total_and_page_use_the_same_filter(
    protocol, display_filter, expected_filter, offset, total
):
    frames = "\n".join(str(i + 1) for i in range(total))
    packets = json.dumps([{"_source": {"layers": {}}}] * total)
    with patch.object(inspect, "_run_tshark", side_effect=[frames, packets]) as tshark:
        result = inspect.inspect_capture(
            MagicMock(),
            "node",
            "/tmp/capture.pcapng",
            view="protocol",
            protocol=protocol,
            display_filter=display_filter,
            limit=1,
            offset=offset,
        )
    for call in tshark.call_args_list:
        args = call.args[3]
        assert "-Y" in args
        assert args[args.index("-Y") + 1] == expected_filter
    assert result["total_available"] == total
    assert result["returned"] == min(1, max(0, total - offset))
    assert result["truncated"] is (offset + 1 < total)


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
@pytest.mark.parametrize(
    "row",
    [
        "192.0.2.1 <-> 192.0.2.2 21 18 kB 21 1655 bytes 42 20 kB 0.5 1.5",
        "192.0.2.1 <-> 192.0.2.2 21 18000 21 1655 42 20000 0.5 1.5",
        "192.0.2.1 <-> 192.0.2.2 21 18 kB 21 1655 bytes 42 0.00000002 TB 0.5 1.5",
    ],
)
def test_conversation_bytes_keep_native_units(row):
    result = inspect._parse_conversations(row)
    assert result[0]["frames"] == 42
    assert result[0]["bytes"] == 20000


@pytest.mark.unit
@pytest.mark.parametrize("size", ["20 kB", "0.02 MB", "0.00000002 TB", "20000"])
def test_endpoint_bytes_keep_native_units(size):
    row = f"192.0.2.1 42 {size} 21 18000 21 1655"
    assert inspect._parse_endpoints(row) == [
        {"address": "192.0.2.1", "frames": 42, "bytes": 20000}
    ]


@pytest.mark.unit
def test_summary_filters_each_statistics_tap(monkeypatch):
    commands = []

    def run(runtime, device, path, args):
        commands.append(args)
        return ""

    monkeypatch.setattr(inspect, "_run_tshark", run)
    monkeypatch.setattr(inspect, "tshark_version", lambda *args: None)
    inspect._inspect_summary(None, "node", "/tmp/a.pcap", "tcp.port == 443")
    taps = [args[args.index("-z") + 1] for args in commands if "-z" in args]
    assert taps == [
        "io,phs,tcp.port == 443",
        "conv,ip,tcp.port == 443",
        "endpoints,ip,tcp.port == 443",
    ]


@pytest.mark.unit
class TestClampStartLimits:
    def test_uses_defaults_when_agent_omits_args(self) -> None:
        limits = clamp_start_limits(
            max_duration_sec=None,
            max_packets=None,
            max_bytes=None,
        )
        assert limits.max_duration_sec == HARD_MAX_DURATION_SEC
        assert limits.max_packets == HARD_MAX_PACKETS

    def test_accepts_agent_values_within_ceiling(self) -> None:
        limits = clamp_start_limits(
            max_duration_sec=10,
            max_packets=100,
            max_bytes=None,
        )
        assert limits.max_duration_sec == 10
        assert limits.max_packets == 100

    def test_clamps_agent_values_above_ceiling(self) -> None:
        limits = clamp_start_limits(
            max_duration_sec=60,
            max_packets=5000,
            max_bytes=None,
        )
        assert limits.max_duration_sec == HARD_MAX_DURATION_SEC
        assert limits.max_packets == HARD_MAX_PACKETS

    def test_rejects_non_positive_duration(self) -> None:
        with pytest.raises(ValueError, match="max_duration_sec"):
            clamp_start_limits(max_duration_sec=0, max_packets=None, max_bytes=None)


@pytest.mark.unit
class TestClampInspectLimit:
    def test_defaults_to_page_size(self) -> None:
        assert clamp_inspect_limit(None) == HARD_INSPECT_PAGE_SIZE

    def test_clamps_above_ceiling(self) -> None:
        assert clamp_inspect_limit(100) == HARD_INSPECT_PAGE_SIZE

    def test_accepts_agent_page_size(self) -> None:
        assert clamp_inspect_limit(10) == 10


# --- protocol fields --------------------------------------------------------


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
    @pytest.mark.parametrize(
        ("limit", "offset", "returned", "truncated"),
        [(2, 0, 2, True), (2, 2, 2, True), (2, 4, 1, False), (2, 5, 0, False)],
    )
    def test_expert_groups_keep_their_meaning_and_paginate(
        self, limit, offset, returned, truncated
    ) -> None:
        output = (
            Path(__file__).resolve().parents[2]
            / "fixtures/packet_capture/tshark_expert.txt"
        ).read_text()
        frames = "\n".join(str(number) for number in range(1, 17))
        with patch.object(inspect, "_run_tshark", side_effect=[frames, output]):
            payload = inspect.inspect_capture(
                MagicMock(),
                "pc1",
                "/tmp/capture.pcapng",
                view="expert",
                limit=limit,
                offset=offset,
            )
        expected = [
            {
                "frequency": 1,
                "severity": "note",
                "group": "Sequence",
                "protocol": "TCP",
                "summary": "This frame initiates the connection closing",
            },
            {
                "frequency": 1,
                "severity": "note",
                "group": "Sequence",
                "protocol": "TCP",
                "summary": "This frame undergoes the connection closing",
            },
            {
                "frequency": 1,
                "severity": "chat",
                "group": "Sequence",
                "protocol": "TCP",
                "summary": "Connection establish request (SYN): server port 64012",
            },
            {
                "frequency": 1,
                "severity": "chat",
                "group": "Sequence",
                "protocol": "TCP",
                "summary": "Connection establish acknowledge (SYN+ACK): server port 64012",
            },
            {
                "frequency": 2,
                "severity": "chat",
                "group": "Sequence",
                "protocol": "TCP",
                "summary": "Connection finish (FIN)",
            },
        ]
        assert payload["data"]["items"] == expected[offset : offset + limit]
        assert payload["returned"] == returned
        assert payload["total_available"] == 5
        assert payload["offset"] == offset
        assert payload["truncated"] is truncated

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
            return "1\n2\n" if "fields" in args else json.dumps(packets)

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
        runtime.exec.side_effect = ["/usr/bin/tshark", "__rc=0"]
        with patch.object(inspect, "_host_tshark") as host:
            inspect._run_tshark(runtime, "pc1", "/tmp/x", ["-r", "/tmp/x"])
        host.assert_not_called()
        assert "tshark -r /tmp/x" in runtime.exec.call_args.args[1]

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


# --- registry / gateway -----------------------------------------------------


@pytest.mark.unit
class TestPacketCaptureRegistry:
    def test_selected_by_default(self) -> None:
        servers = select_diagnosis_servers("simple_bgp", backend="kathara")
        assert DIAGNOSIS_PACKET_CAPTURE_SERVER in servers
        assert servers.index(DIAGNOSIS_PACKET_CAPTURE_SERVER) == 1
        assert "kathara_frr_mcp_server" not in servers

    def test_gateway_mount_registered(self) -> None:
        assert DIAGNOSIS_PACKET_CAPTURE_SERVER in MCP_SERVER_SPECS

    def test_start_targets_device(self) -> None:
        assert TOOL_NODE_ARGUMENTS["packet_capture_start"] == ("device",)


# --- mocked lifecycle -------------------------------------------------------


class FakeRuntime:
    def __init__(self) -> None:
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
        if "echo $! >" in command and "nohup" in command:
            return ""
        if command.startswith("cat /tmp/capture-") and command.endswith(".pid"):
            return "4242"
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
        if "then echo ready; break" in command:
            return "ready"
        if "wc -c <" in command:
            return "11"
        if "tcpdump -r" in command and "wc -l" in command:
            return "2"
        if "dumpcap -v" in command:
            return ""
        if command == "sleep 0.5":
            return ""
        return ""


@pytest.mark.unit
class TestCaptureLifecycle:
    def test_zero_packets_still_has_a_valid_capture_file(self) -> None:
        class EmptyCaptureRuntime(FakeRuntime):
            def exec(self, node, command, timeout=10):
                if "wc -c <" in command:
                    return "24"
                if "tcpdump -r" in command and "wc -l" in command:
                    return "0"
                return super().exec(node, command, timeout)

        manager = CaptureManager(runtime=EmptyCaptureRuntime())
        capture_id = manager.start(device="client1", interface="eth0")["capture_id"]
        stopped = manager.stop(capture_id)
        assert stopped["artifact"]["tshark_version"].startswith("TShark "), stopped
        assert stopped["packet_count"] == 0
        assert stopped["captured_bytes"] == 24
        assert stopped["artifact"]["remote_path"]

    def test_missing_output_is_failed_not_an_empty_artifact(self) -> None:
        class MissingOutputRuntime(FakeRuntime):
            def exec(self, node, command, timeout=10):
                if "wc -c <" in command:
                    return "missing"
                return super().exec(node, command, timeout)

        runtime = MissingOutputRuntime()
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

    def test_stop_persists_meta_on_node_only(self, tmp_path: Path) -> None:
        runtime = FakeRuntime()
        manager = CaptureManager(runtime=runtime)
        started = manager.start(device="router1", interface="eth0")
        capture_id = started["capture_id"]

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

    def test_stop_without_tshark_still_stops(self, monkeypatch) -> None:
        def unavailable(*args):
            raise RuntimeError("tshark failed (rc=125): no image")

        monkeypatch.setattr(inspect, "tshark_version", unavailable)
        runtime = FakeRuntime()
        manager = CaptureManager(runtime=runtime)
        capture_id = manager.start(device="router1", interface="eth0")["capture_id"]

        stopped = manager.stop(capture_id)

        assert stopped["artifact"]["tshark_version"] is None
        assert read_meta(runtime, capture_id)["status"] == "stopped"

    def test_inspect_requires_stopped_capture(self) -> None:
        runtime = FakeRuntime()
        manager = CaptureManager(runtime=runtime)
        started = manager.start(device="client1", interface="eth0")
        with pytest.raises(RuntimeError, match="not stopped"):
            manager.inspect(started["capture_id"], view="summary")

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


@pytest.mark.unit
@pytest.mark.parametrize(
    ("converted", "native", "linux"),
    [
        (True, "ether2", "eth0"),
        (True, "ether5", "eth3"),
        (False, "ether2", "eth1"),
        (False, "ether5", "eth4"),
    ],
)
def test_routeros_capture_ports_follow_declared_layout(converted, native, linux):
    from nika.service.packet_capture.capture_backend import capture_device

    runtime = FakeRuntime()
    runtime._net_env = SimpleNamespace(
        native_routers={"router1": "routeros"} if converted else {},
        machine_identities={"router1": SimpleNamespace(capabilities={"routeros"})},
    )
    assert capture_device(runtime, "router1", native) == linux
    assert capture_device(runtime, "router1", "eth2") == "eth2"
    assert capture_device(runtime, "router1", "any") == "any"
    assert capture_device(runtime, "client1", native) == native


@pytest.mark.unit
def test_missing_routeros_port_fails_before_capture():

    class MissingPort(FakeRuntime):
        def exec(self, node, command, timeout=10):
            if command.startswith("[ -e /sys/class/net/eth97"):
                self.commands.append((node, command))
                return "missing"
            if command.startswith("ls /sys/class/net"):
                return "lo\neth0\n"
            return super().exec(node, command, timeout)

    runtime = MissingPort()
    runtime._net_env = SimpleNamespace(
        native_routers={"router1": "routeros"},
        machine_identities={"router1": SimpleNamespace(capabilities={"routeros"})},
    )
    with pytest.raises(ValueError, match="ether99.*Available interfaces: lo, eth0"):
        CaptureManager(runtime=runtime).start(device="router1", interface="ether99")
    assert not any("nohup" in command for _node, command in runtime.commands)


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["fail", "stall", "ready"])
def test_capture_writer_startup(mode: str, tmp_path: Path, monkeypatch) -> None:
    binary = tmp_path / "dumpcap"
    binary.write_text(
        "#!/bin/sh\n"
        'while [ "$#" -gt 0 ]; do if [ "$1" = -w ]; then shift; out=$1; fi; shift; done\n'
        + {
            "fail": "echo 'invalid capture filter' >&2; exit 1\n",
            "stall": "exec sleep 30\n",
            "ready": 'printf "pcap-header" > "$out"; exec sleep 30\n',
        }[mode]
    )
    binary.chmod(0o755)
    remote, pid = str(tmp_path / "capture.pcapng"), str(tmp_path / "capture.pid")
    monkeypatch.setattr(
        "nika.service.packet_capture.capture_backend.remote_paths",
        lambda _: (remote, pid),
    )

    def execute(node, command, *, timeout=10):
        command = command.replace(
            f"/tmp/capture-{tmp_path.name}.log", str(tmp_path / "capture.log")
        )
        return subprocess.check_output(
            command,
            shell=True,
            text=True,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        )

    runtime = SimpleNamespace(exec=execute)
    try:
        if mode == "ready":
            assert (
                start_capture(
                    runtime,
                    capture_id=tmp_path.name,
                    device="node",
                    interface="lo",
                    capture_filter=None,
                    limits=CaptureLimits(max_duration_sec=30, max_packets=10),
                ).remote_path
                == remote
            )
        else:
            with pytest.raises(RuntimeError, match="Failed to start capture"):
                start_capture(
                    runtime,
                    capture_id=tmp_path.name,
                    device="node",
                    interface="lo",
                    capture_filter=None,
                    limits=CaptureLimits(max_duration_sec=30, max_packets=10),
                )
    finally:
        if Path(pid).exists():
            execute("node", f'kill $(cat "{pid}") 2>/dev/null || true')


# --- live e2e ---------------------------------------------------------------


@pytest.mark.e2e
@pytest.mark.skipif(not docker_available(), reason="Docker not available")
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

    @pytest.mark.parametrize("capture_backend", ["dumpcap", "tcpdump"])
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

        available = runtime.exec(
            self.CAPTURE_HOST, f"command -v {capture_backend} || true"
        ).strip()
        if not available:
            pytest.skip(f"{capture_backend} is not installed in the test image")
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
        assert stopped["artifact"]["tshark_version"].startswith("TShark "), stopped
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

        # The capture contains ICMP only. Other protocols must report zero.
        absent = manager.inspect(capture_id, view="protocol", protocol="tcp", limit=1)
        assert absent["returned"] == 0, absent
        assert absent["total_available"] == 0, absent
        assert absent["truncated"] is False, absent
        filtered = manager.inspect(capture_id, view="packets", display_filter="icmp")
        assert protocol["total_available"] == filtered["total_available"], protocol

        summary = manager.inspect(capture_id, view="summary")
        assert summary["data"]["tshark_version"].startswith("TShark "), summary
        conversations = summary["data"]["conversations"]
        assert conversations, summary
        assert all(row["frames"] > 0 and row["bytes"] > 0 for row in conversations)
        assert all(
            row["port_a"] is None and row["port_b"] is None for row in conversations
        )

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


@pytest.mark.unit
@pytest.mark.parametrize(
    ("profile", "server"),
    [
        ("iosxr", "kathara_iosxr_mcp_server"),
        ("routeros", "kathara_routeros_mcp_server"),
    ],
)
def test_device_profile_sessions_get_their_router_cli(profile, server) -> None:
    from nika.mcp.registry import select_diagnosis_servers

    assert server not in select_diagnosis_servers("dc_clos")
    assert server in select_diagnosis_servers("dc_clos", device_profile=profile)
