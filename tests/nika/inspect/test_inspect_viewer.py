"""Unit tests for the session viewer."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from nika.inspect.adapters import (
    adapt_agent_event,
    adapt_nika_event,
    load_nika_events,
)
from nika.inspect.catalog import discover_sessions, list_sessions, summarize_session_dir
from nika.inspect.models import CanonicalTraceEvent
from nika.inspect.server import create_inspect_app
from nika.inspect.timeline import merge_timelines

pytestmark = pytest.mark.unit


def _write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n",
        encoding="utf-8",
    )


@pytest.fixture
def fixture_root(tmp_path: Path) -> Path:
    finished = tmp_path / "20260101-120000-abc123"
    finished.mkdir()
    _write_json(
        finished / "run.json",
        {
            "session_id": "20260101-120000-abc123",
            "status": "finished",
            "scenario_name": "dc_clos",
            "scenario_topo_size": "s",
            "agent_type": "byo.langgraph",
            "model": "gpt-test",
            "start_time": "2026-01-01T12:00:00",
            "end_time": "2026-01-01T12:05:00",
            "problem_names": ["link_down"],
            "failure_domain": "link",
            "outcome": "success",
        },
    )
    _write_jsonl(
        finished / "nika.jsonl",
        [
            {
                "timestamp": "2026-01-01T12:01:05",
                "level": "INFO",
                "event": "env_start",
                "message": "Lab deployed",
                "data": {"scenario": "dc_clos"},
            },
            {
                "timestamp": "2026-01-01T12:01:08",
                "level": "INFO",
                "event": "failure_injected",
                "message": "Injected link_down",
                "data": {"problem": "link_down"},
            },
            {
                "timestamp": "2026-01-01T12:01:09",
                "level": "INFO",
                "event": "agent_start",
                "message": "Agent started",
            },
            {
                "timestamp": "2026-01-01T12:02:35",
                "level": "INFO",
                "event": "eval_metrics_saved",
                "message": "Metrics written",
            },
        ],
    )
    _write_jsonl(
        finished / "messages.jsonl",
        [
            {
                "timestamp": "2026-01-01T12:01:10",
                "phase": "diagnosis",
                "event": "agent_start",
            },
            {
                "timestamp": "2026-01-01T12:01:12",
                "phase": "diagnosis",
                "event": "tool_start",
                "tool": {"name": "ping"},
                "input": '{"host": "pc2"}',
                "tool_call_id": "call_1",
            },
            {
                "timestamp": "2026-01-01T12:01:14",
                "phase": "diagnosis",
                "event": "tool_end",
                "tool": {"name": "ping"},
                "input": '{"host": "pc2"}',
                "output": "100% packet loss",
                "tool_call_id": "call_1",
            },
            {
                "timestamp": "2026-01-01T12:02:34",
                "phase": "submission",
                "event": "diagnosis_frozen",
                "report": {"root_causes": []},
            },
        ],
    )
    _write_json(
        finished / "ground_truth.json",
        {
            "is_anomaly": True,
            "root_causes": [
                {
                    "resource_id": "link/s1/eth1",
                    "fault_type": "link_down",
                }
            ],
        },
    )
    _write_json(
        finished / "submission.json",
        {
            "is_anomaly": True,
            "root_causes": [
                {
                    "resource_id": "link/s1/eth1",
                    "fault_type": "link_down",
                }
            ],
        },
    )
    _write_json(
        finished / "eval_metrics.json",
        {
            "detection_score": 1.0,
            "rca_f1": 1.0,
            "localization_f1": 1.0,
            "steps": 3,
            "tool_calls": 1,
        },
    )

    running = tmp_path / "20260101-130000-run999"
    running.mkdir()
    _write_json(
        running / "run.json",
        {
            "session_id": "20260101-130000-run999",
            "status": "running",
            "scenario_name": "campus",
            "agent_type": "cli.codex",
            "start_time": "2026-01-01T13:00:00",
        },
    )
    _write_jsonl(
        running / "nika.jsonl",
        [
            {
                "timestamp": "2026-01-01T13:00:01",
                "level": "INFO",
                "event": "env_start",
                "message": "deploying",
            }
        ],
    )
    return tmp_path


class TestAdapters:
    def test_agent_tool_events(self) -> None:
        start = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:00",
                "phase": "diagnosis",
                "event": "tool_start",
                "tool": {"name": "exec"},
                "input": "vtysh -c 'show ip bgp'",
                "tool_call_id": "t1",
            },
            index=0,
        )
        assert start.source == "agent"
        assert start.kind == "tool_call"
        assert start.tool is not None
        assert start.tool.name == "exec"
        assert "vtysh" in str(start.tool.input)

        end = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:01",
                "phase": "diagnosis",
                "event": "tool_end",
                "tool": {"name": "exec"},
                "output": "BGP table",
                "tool_call_id": "t1",
            },
            index=1,
        )
        assert end.kind == "tool_result"

    def test_llm_retry_and_end_error_are_llm_kind(self) -> None:
        retry = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:00",
                "phase": "diagnosis",
                "event": "llm_retry",
                "error": "Request timed out.",
                "failed_attempt": 1,
                "next_attempt": 2,
                "max_retries": 2,
                "run_id": "r1",
            },
            index=0,
        )
        assert retry.kind == "llm"
        assert retry.event == "llm_retry"
        assert "timed out" in retry.summary.lower()

        err = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:01",
                "phase": "diagnosis",
                "event": "llm_end_error",
                "error": "APITimeoutError",
                "run_id": "r1",
            },
            index=1,
        )
        assert err.kind == "llm"
        assert err.event == "llm_end_error"

    def test_codex_tool_start_parses_json_io(self) -> None:
        start = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:00",
                "event": "tool_start",
                "tool": {"name": "run_pingmesh_snapshot"},
                "input": '{"count": 2, "targets": ["dhcp_server"]}',
            },
            index=0,
        )
        assert start.tool is not None
        assert start.tool.input == {"count": 2, "targets": ["dhcp_server"]}

        end = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:01",
                "event": "tool_end",
                "tool": {"name": "run_pingmesh_snapshot"},
                "output": '{"endpoints": {"dhcp_server": "10.0.0.1"}}',
            },
            index=1,
        )
        assert end.tool is not None
        assert end.tool.output == {"endpoints": {"dhcp_server": "10.0.0.1"}}

    def test_codex_mcp_item_without_tool_start_keeps_arguments(self) -> None:
        start = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:00",
                "event": "item.started",
                "codex_event": {
                    "item": {
                        "type": "mcp_tool_call",
                        "tool": "run_pingmesh_snapshot",
                        "arguments": {"count": 2, "targets": ["a"]},
                    }
                },
            },
            index=0,
        )
        assert start.kind == "tool_call"
        assert start.tool is not None
        assert start.tool.name == "run_pingmesh_snapshot"
        assert start.tool.input == {"count": 2, "targets": ["a"]}

    def test_load_agent_events_keeps_tool_and_message_rows(
        self, tmp_path: Path
    ) -> None:
        from nika.inspect.adapters import load_agent_events

        session = tmp_path / "sess"
        session.mkdir()
        rows = [
            {
                "timestamp": "2026-01-01T12:00:00",
                "event": "tool_start",
                "tool": {"name": "run_pingmesh_snapshot"},
                "input": '{"count": 1}',
            },
            {
                "timestamp": "2026-01-01T12:00:01",
                "event": "tool_end",
                "tool": {"name": "run_pingmesh_snapshot"},
                "output": '{"ok": true}',
            },
            {
                "timestamp": "2026-01-01T12:00:02",
                "event": "item.completed",
                "codex_event": {"item": {"type": "agent_message", "text": "hello"}},
            },
            {
                "timestamp": "2026-01-01T12:00:03",
                "event": "item.completed",
                "codex_event": {"item": {"type": "reasoning", "text": "thinking"}},
            },
        ]
        (session / "messages.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
        )
        events = load_agent_events(session)
        assert [e.event for e in events] == [
            "tool_start",
            "tool_end",
            "item.completed",
            "item.completed",
        ]
        assert events[0].tool is not None
        assert events[0].tool.input == {"count": 1}
        assert events[1].tool is not None
        assert events[1].tool.output == {"ok": True}
        assert events[2].kind == "llm"
        assert events[3].kind == "llm"
        assert events[3].title == "reasoning"

    def test_codex_error_summarizes_without_embedded_transcript(self) -> None:
        """Provider errors that echo the full chat must not blow up the timeline."""
        messages = [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "x" * 200}],
            }
            for _ in range(50)
        ]
        inner = (
            "197 validation errors:\n"
            "  {'type': 'string_type', 'loc': ('body', 'input', 'str'), "
            "'msg': 'Input should be a valid string', 'input': " + repr(messages) + "}"
        )
        blob = json.dumps(
            {"error": {"message": inner, "type": "invalid_request_error"}}
        )
        assert len(blob) > 5_000

        event = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:00",
                "phase": "diagnosis",
                "event": "error",
                "codex_event": {"type": "error", "message": blob},
            },
            index=0,
        )
        assert event.event == "error"
        assert "197 validation errors" in event.summary
        assert "Input should be a valid string" in event.summary
        assert "input_text" not in event.summary
        raw_msg = (event.raw.get("codex_event") or {}).get("message")
        assert isinstance(raw_msg, str)
        assert len(raw_msg) < len(blob)
        assert "chars total]" in raw_msg

        failed = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:01",
                "phase": "diagnosis",
                "event": "turn.failed",
                "codex_event": {
                    "type": "turn.failed",
                    "error": {"message": blob},
                },
            },
            index=1,
        )
        assert failed.event == "turn.failed"
        assert "Input should be a valid string" in failed.summary

    def test_codex_item_error_uses_message_field(self) -> None:
        event = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:00",
                "event": "item.completed",
                "codex_event": {
                    "item": {
                        "type": "error",
                        "message": "Model metadata for `qwen-local` not found.",
                    }
                },
            },
            index=0,
        )
        assert event.title == "warning"
        assert event.kind == "system"
        assert "qwen-local" in event.summary

    def test_codex_turn_failed_is_llm_kind(self) -> None:
        started = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:00",
                "phase": "diagnosis",
                "event": "turn.started",
                "codex_event": {"type": "turn.started"},
            },
            index=0,
        )
        assert started.kind == "llm"
        assert started.event == "turn.started"

        failed = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:01",
                "phase": "diagnosis",
                "event": "turn.failed",
                "codex_event": {
                    "type": "turn.failed",
                    "error": {"message": "stream disconnected before completion"},
                },
            },
            index=1,
        )
        assert failed.kind == "llm"
        assert failed.event == "turn.failed"
        assert "stream disconnected" in failed.summary

    def test_codex_bookkeeping_and_reconnect_are_system(self) -> None:
        for event_name, title in (
            ("mcp_config", "mcp_config"),
            ("subprocess_start", "subprocess_start"),
            ("thread.started", "thread started"),
        ):
            adapted = adapt_agent_event(
                {
                    "timestamp": "2026-01-01T12:00:00",
                    "phase": "diagnosis",
                    "event": event_name,
                },
                index=0,
            )
            assert adapted.kind == "system", event_name
            assert adapted.title == title

        reconnect = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:01",
                "phase": "diagnosis",
                "event": "error",
                "codex_event": {
                    "type": "error",
                    "message": "Reconnecting... 1/5 (stream disconnected)",
                },
            },
            index=1,
        )
        assert reconnect.kind == "system"
        assert reconnect.title == "error"
        assert "Reconnecting" in reconnect.summary

        sub = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:02",
                "phase": "diagnosis",
                "event": "subprocess_error",
                "returncode": 1,
                "stderr": (
                    "Reading additional input from stdin...\n"
                    "2026-01-01T12:00:02Z ERROR codex_core::tools::router: "
                    "error=unsupported call: frr_show_ip_route\n"
                ),
            },
            index=2,
        )
        assert sub.kind == "system"
        assert sub.title == "subprocess_error"
        assert "unsupported call: frr_show_ip_route" in sub.summary
        assert "Reading additional input" not in sub.summary

    def test_claude_stream_json_tool_and_text(self) -> None:
        text = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:00",
                "phase": "diagnosis",
                "event": "assistant",
                "claude_event": {
                    "type": "assistant",
                    "message": {
                        "model": "claude-test",
                        "content": [{"type": "text", "text": "Checking link state"}],
                    },
                },
            },
            index=0,
        )
        assert text.kind == "llm"
        assert "Checking link state" in text.summary

        start = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:01",
                "phase": "diagnosis",
                "event": "assistant",
                "claude_event": {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "call_1",
                                "name": "mcp__kathara__ethtool",
                                "input": {"host_name": "s1", "intf_name": "eth0"},
                            }
                        ]
                    },
                },
            },
            index=1,
        )
        assert start.kind == "tool_call"
        assert start.tool is not None
        assert start.tool.name == "mcp__kathara__ethtool"
        assert start.tool.tool_call_id == "call_1"
        assert start.tool.input == {"host_name": "s1", "intf_name": "eth0"}

        end = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:02",
                "phase": "diagnosis",
                "event": "user",
                "claude_event": {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "call_1",
                                "content": "Link detected: no",
                            }
                        ],
                    },
                },
            },
            index=2,
        )
        assert end.kind == "tool_result"
        assert end.tool is not None
        assert end.tool.tool_call_id == "call_1"
        assert end.tool.output == "Link detected: no"

        err = adapt_agent_event(
            {
                "timestamp": "2026-01-01T12:00:03",
                "event": "user",
                "claude_event": {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "call_2",
                                "content": "NIKA access denied",
                                "is_error": True,
                            }
                        ]
                    },
                },
            },
            index=3,
        )
        assert err.kind == "tool_error"
        assert err.tool is not None
        assert err.tool.output == "NIKA access denied"
        assert err.tool.error == "NIKA access denied"

    def test_claude_string_message_tool_result(self) -> None:
        """Claude sometimes logs tool errors as a string message + tool_use_result."""
        end = adapt_agent_event(
            {
                "timestamp": "2026-09-21T15:47:41.860823+00:00",
                "phase": "diagnosis",
                "event": "user",
                "claude_event": {
                    "type": "user",
                    "message": (
                        "Error executing tool frr_show_ip_route: "
                        "Session 'x' is not running."
                    ),
                    "parent_tool_use_id": None,
                    "tool_use_result": (
                        "Error: Error executing tool frr_show_ip_route: "
                        "Session 'x' is not running."
                    ),
                },
            },
            index=0,
        )
        assert end.kind == "tool_error"
        assert end.tool is not None
        assert end.tool.output is not None
        assert "frr_show_ip_route" in str(end.tool.output)
        assert end.tool.error is not None

    def test_claude_request_duration_spans_response_blocks(
        self, tmp_path: Path
    ) -> None:
        from nika.inspect.adapters import load_agent_events

        def assistant(ts: str, message_id: str, block: dict) -> dict:
            return {
                "timestamp": ts,
                "phase": "diagnosis",
                "event": "assistant",
                "claude_event": {
                    "type": "assistant",
                    "message": {"id": message_id, "content": [block]},
                },
            }

        def tool_result(ts: str) -> dict:
            return {
                "timestamp": ts,
                "phase": "diagnosis",
                "event": "user",
                "claude_event": {
                    "type": "user",
                    "message": {
                        "content": [{"type": "tool_result", "tool_use_id": "t"}]
                    },
                },
            }

        tool_use = {"type": "tool_use", "id": "t", "name": "ping", "input": {}}
        rows = [
            {
                "timestamp": "2026-01-01T12:00:00+00:00",
                "phase": "diagnosis",
                "event": "system",
                "claude_event": {"type": "system", "subtype": "init"},
            },
            assistant(
                "2026-01-01T12:00:03+00:00",
                "m1",
                {"type": "thinking", "thinking": "plan"},
            ),
            assistant("2026-01-01T12:00:05+00:00", "m1", tool_use),
            tool_result("2026-01-01T12:00:06+00:00"),
            assistant("2026-01-01T12:00:07+00:00", "m1", tool_use),
            tool_result("2026-01-01T12:00:10+00:00"),
            assistant("2026-01-01T12:00:12+00:00", "m2", tool_use),
            tool_result("2026-01-01T12:00:13+00:00"),
            assistant(
                "2026-01-01T12:00:14+00:00",
                "m3",
                {"type": "text", "text": "done"},
            ),
        ]
        session = tmp_path / "sess"
        session.mkdir()
        _write_jsonl(session / "messages.jsonl", rows)

        events = load_agent_events(session)
        durations = {e.id: e.duration_ms for e in events if e.duration_ms}
        # m1: init 12:00:00 → last block 12:00:07; m2 has no llm row;
        # m3: tool result 12:00:13 → 12:00:14.
        assert durations == {"agent-1": 7000.0, "agent-8": 1000.0}
        # Each block starts where the previous block of its response ended.
        starts = {e.id: e.start_timestamp for e in events if e.start_timestamp}
        assert starts == {
            "agent-1": "2026-01-01T12:00:00+00:00",
            "agent-2": "2026-01-01T12:00:03+00:00",
            "agent-4": "2026-01-01T12:00:05+00:00",
            "agent-6": "2026-01-01T12:00:10+00:00",
            "agent-8": "2026-01-01T12:00:13+00:00",
        }

    def test_phase_prompt_is_first_llm_turn_input(self, tmp_path: Path) -> None:
        from nika.inspect.adapters import load_agent_events

        prompts = {p: f"{p} instructions\n\nTask: " + "x" * 5000 for p in "abcd"}
        tool_use = {
            "event": "assistant",
            "claude_event": {
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "name": "ping"}]},
            },
        }
        rows: list[dict] = []
        for phase, prompt in prompts.items():
            rows.append({"phase": phase, "event": "prompt", "text": prompt})
            if phase == "b":
                continue  # failed before reaching the model
            if phase == "c":
                rows.append({"phase": phase, **tool_use})
            rows += [
                {"phase": phase, "event": "llm_start"},
                {"phase": phase, "event": "llm_end", "text": "ok"},
            ]
        session = tmp_path / "sess"
        session.mkdir()
        _write_jsonl(session / "messages.jsonl", rows)

        events = load_agent_events(session)
        assert events[0].kind == "system"
        # Full prompt (not slimmed) on the phase's first model output, and
        # only when that output is an LLM turn of the same phase.
        assert {e.id: e.raw["prompt"] for e in events if "prompt" in e.raw} == {
            "agent-1": prompts["a"],
            "agent-9": prompts["d"],
        }

    def test_nika_lifecycle_event(self) -> None:
        event = adapt_nika_event(
            {
                "timestamp": "2026-01-01T12:00:00",
                "event": "failure_injected",
                "message": "done",
                "data": {"problem": "mtu_mismatch"},
            },
            index=0,
        )
        assert event.source == "nika"
        assert event.kind == "lifecycle"
        # Ledger row reads exactly like the CLI line; data stays in raw.
        assert event.title == "failure_injected"
        assert event.summary == "done"
        assert event.raw["data"] == {"problem": "mtu_mismatch"}

    def test_nika_progress_runs_fold_into_one_row(self, tmp_path: Path) -> None:
        rows = [
            ("env_preload_progress", "importing images on node0", "12:00:00"),
            ("env_preload_progress", "importing images on node1", "12:00:30"),
            ("env_preload_progress", "preload complete", "12:01:30"),
            ("env_start", "Started network environment", "12:02:00"),
        ]
        (tmp_path / "nika.jsonl").write_text(
            "".join(
                json.dumps(
                    {
                        "timestamp": f"2026-01-01T{ts}",
                        "level": "INFO",
                        "event": event,
                        "message": message,
                    }
                )
                + "\n"
                for event, message, ts in rows
            ),
            encoding="utf-8",
        )
        events = load_nika_events(tmp_path)
        assert [e.title for e in events] == ["env_preload_progress", "env_start"]
        progress = events[0]
        assert progress.summary == "preload complete"
        assert progress.duration_ms == 90_000
        assert [step["message"] for step in progress.raw["steps"]] == [
            message for _, message, _ in rows[:3]
        ]


class TestTimelineMerge:
    def test_merge_orders_injection_before_tools(self) -> None:
        nika = [
            CanonicalTraceEvent(
                id="nika-0",
                timestamp="2026-01-01T12:01:08",
                source="nika",
                kind="lifecycle",
                title="failure_injected",
                event="failure_injected",
            )
        ]
        agent = [
            CanonicalTraceEvent(
                id="agent-0",
                timestamp="2026-01-01T12:01:12",
                source="agent",
                kind="tool_call",
                title="tool ping",
                event="tool_start",
            ),
            CanonicalTraceEvent(
                id="agent-1",
                timestamp="2026-01-01T12:01:08",
                source="agent",
                kind="phase",
                title="agent_start",
                event="agent_start",
            ),
        ]
        merged = merge_timelines(agent, nika)
        assert [e.id for e in merged] == ["nika-0", "agent-1", "agent-0"]
        assert merged[0].source == "nika"


class TestCatalog:
    def test_list_filters_status_and_scenario(self, fixture_root: Path) -> None:
        all_sessions = list_sessions(results_root=fixture_root, status="all")
        assert len(all_sessions) == 2

        finished = list_sessions(results_root=fixture_root, status="finished")
        assert len(finished) == 1
        assert finished[0].session_id == "20260101-120000-abc123"
        assert finished[0].rca_f1 == 1.0
        assert finished[0].artifacts.messages is True

        filtered = list_sessions(
            results_root=fixture_root, status="all", scenario="campus"
        )
        assert len(filtered) == 1
        assert filtered[0].status == "running"

    def test_discover_skips_session_with_invalid_metrics(self, tmp_path: Path) -> None:
        good = tmp_path / "good"
        good.mkdir()
        _write_json(good / "run.json", {"session_id": "good", "status": "running"})
        bad = tmp_path / "bad"
        bad.mkdir()
        _write_json(bad / "run.json", {"session_id": "bad", "status": "finished"})
        _write_json(bad / "eval_metrics.json", {"rca_f1": {"nested": True}})
        items = discover_sessions(results_root=tmp_path)
        assert [s.session_id for s in items] == ["good"]

    def test_summarize_running(self, fixture_root: Path) -> None:
        summary = summarize_session_dir(fixture_root / "20260101-130000-run999")
        assert summary is not None
        assert summary.status == "running"
        assert summary.is_benchmark is False
        assert summary.rca_match is None

    def test_steps_count_diagnosis_model_replies(self, tmp_path: Path) -> None:
        def claude_reply(
            message_id: str, *blocks: dict, phase="diagnosis", parent=None
        ) -> dict:
            return {
                "timestamp": "2026-01-01T12:00:00",
                "phase": phase,
                "event": "assistant",
                "claude_event": {
                    "type": "assistant",
                    "message": {"id": message_id, "content": list(blocks)},
                    "parent_tool_use_id": parent,
                },
            }

        thinking = {"type": "thinking", "thinking": ""}
        text = {"type": "text", "text": "Checking r1."}
        ping = {"type": "tool_use", "id": "t1", "name": "ping", "input": {}}
        _write_json(tmp_path / "run.json", {"session_id": "s", "status": "finished"})
        # Claude Code logs each block of a reply as its own row.
        _write_jsonl(
            tmp_path / "messages.jsonl",
            [
                claude_reply("m1", thinking),
                claude_reply("m1", text),
                claude_reply("m1", ping, {**ping, "id": "t2"}),
                claude_reply("m2", text),
                # A sub-agent's reply is outside the agent's step budget.
                claude_reply("s1", ping, parent="t1"),
                {"phase": "diagnosis", "event": "result", "claude_event": {}},
                claude_reply("m3", text, phase="submission"),
            ],
        )
        assert summarize_session_dir(tmp_path).steps == 2

        # Other agents log a start and an end per model call.
        _write_jsonl(
            tmp_path / "messages.jsonl",
            [
                {"phase": "diagnosis", "event": "llm_start"},
                {"phase": "diagnosis", "event": "llm_retry"},
                {"phase": "diagnosis", "event": "llm_end"},
                {"phase": "diagnosis", "event": "llm_start"},
                {"phase": "diagnosis", "event": "llm_end"},
                {"phase": "submission", "event": "llm_start"},
                {"phase": "submission", "event": "llm_end"},
            ],
        )
        assert summarize_session_dir(tmp_path).steps == 2

        model_calls = tmp_path / "model_calls.jsonl"
        model_calls.touch()
        assert summarize_session_dir(tmp_path).steps == 0
        _write_jsonl(
            model_calls,
            [
                {"phase": "diagnosis", "status": 200, "llm_request": True}
                for _ in range(3)
            ]
            + [{"phase": "submission", "status": 200, "llm_request": True}],
        )
        assert summarize_session_dir(tmp_path).steps == 3
        with model_calls.open("ab") as handle:
            handle.write(b'{"response":"\xe2')
        assert summarize_session_dir(tmp_path).steps == 3
        with model_calls.open("ab") as handle:
            handle.write(b"\n")
        assert summarize_session_dir(tmp_path).steps is None

    def test_rca_match_counts_found_expected_and_wrong_pairs(
        self, tmp_path: Path
    ) -> None:
        def rc(resource_id: str, fault_type: str) -> dict:
            return {"resource_id": resource_id, "fault_type": fault_type}

        _write_json(tmp_path / "run.json", {"session_id": "s", "status": "finished"})
        _write_json(
            tmp_path / "ground_truth.json",
            {
                "root_causes": [
                    rc("link/s1/eth1", "link_down"),
                    rc("node/r1", "cpu_hog"),
                ]
            },
        )
        # Right resource with the wrong fault type is a wrong guess, not a match.
        _write_json(
            tmp_path / "submission.json",
            {
                "root_causes": [
                    rc("link/s1/eth1", "link_down"),
                    rc("node/r1", "mem_leak"),
                    rc("node/r2", "cpu_hog"),
                ]
            },
        )
        _write_json(tmp_path / "eval_metrics.json", {"rca_f1": 0.4})

        match = summarize_session_dir(tmp_path).rca_match

        assert (match.found, match.expected, match.wrong) == (1, 2, 2)

    def test_summarize_aborted_and_error_status(self, tmp_path: Path) -> None:
        aborted = tmp_path / "aborted"
        aborted.mkdir()
        _write_json(
            aborted / "run.json",
            {
                "session_id": "aborted",
                "status": "aborted",
                "end_time": "2026-01-01T12:00:00",
            },
        )
        errored = tmp_path / "errored"
        errored.mkdir()
        _write_json(
            errored / "run.json",
            {
                "session_id": "errored",
                "status": "error",
                "end_time": "2026-01-01T12:00:00",
            },
        )
        interrupted = tmp_path / "interrupted"
        interrupted.mkdir()
        _write_json(
            interrupted / "run.json",
            {
                "session_id": "interrupted",
                "status": "interrupted",
                "end_time": "2026-01-01T12:00:00",
            },
        )

        assert summarize_session_dir(aborted).status == "aborted"
        assert summarize_session_dir(errored).status == "error"
        # Legacy progress wording maps to aborted.
        assert summarize_session_dir(interrupted).status == "aborted"

        assert {
            s.session_id for s in list_sessions(results_root=tmp_path, status="aborted")
        } == {
            "aborted",
            "interrupted",
        }
        assert [
            s.session_id for s in list_sessions(results_root=tmp_path, status="error")
        ] == ["errored"]

    def test_running_session_stage_follows_pipeline(self, tmp_path: Path) -> None:
        session = tmp_path / "live"
        session.mkdir()
        run = {"session_id": "live", "status": "running"}
        _write_json(session / "run.json", run)
        nika: list[dict] = [{"event": "env_verify_progress"}]
        agent: list[dict] = []

        def stage() -> str | None:
            _write_jsonl(session / "nika.jsonl", nika)
            if agent:
                _write_jsonl(session / "messages.jsonl", agent)
            return summarize_session_dir(session).stage

        assert stage() == "deploy"
        nika += [{"event": "env_start"}, {"event": "failure_injected"}]
        assert stage() == "inject"
        nika.append({"event": "agent_start"})
        assert stage() == "agent: starting"
        agent += [
            {"event": "agent_start", "phase": "diagnosis"},
            {"event": "subprocess_start", "phase": "diagnosis"},
        ]
        assert stage() == "agent: diagnosis (starting)"
        agent.append({"event": "assistant", "phase": "diagnosis"})
        assert stage() == "agent: diagnosis"
        nika += [{"event": "agent_end"}, {"event": "env_stop"}]
        assert stage() == "teardown"

        _write_json(session / "run.json", {**run, "status": "finished"})
        assert summarize_session_dir(session).stage is None

    def test_deploy_failure_start_time_falls_back_to_created_at(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        failed = tmp_path / "deploy-failed"
        failed.mkdir()
        _write_json(
            failed / "run.json",
            {
                "session_id": "deploy-failed",
                "status": "error",
                "created_at": "2026-01-01T12:00:00+00:00",
                "end_time": "2026-01-01T14:00:30",
            },
        )

        # end_time is naive server-local; created_at is UTC. Both reach the
        # browser with the server offset so other time zones read them right.
        monkeypatch.setenv("TZ", "Europe/Helsinki")
        time.tzset()
        try:
            summary = summarize_session_dir(failed)
            assert summary.start_time == "2026-01-01T14:00:00+02:00"
            assert summary.end_time == "2026-01-01T14:00:30+02:00"
        finally:
            monkeypatch.undo()
            time.tzset()

    def test_benchmark_trial_enrichment(self, tmp_path: Path) -> None:
        run_root = tmp_path / "bench-demo-run"
        trials = run_root / "trials"
        trial = trials / "dc_clos__link_down__s__t01"
        trial.mkdir(parents=True)
        _write_json(
            run_root / "run.json",
            {
                "run_id": "job-abc",
                "benchmark_id": "nika-pilot",
                "version": "0.2.0",
                "split": "dev",
                "official": False,
                "n_trials": 2,
                "agent_type": "byo.langgraph",
                "model": "gpt-test",
                "scoring": {"id": "rca_f1"},
            },
        )
        _write_json(
            trial / "run.json",
            {
                "session_id": "dc_clos__link_down__s__t01",
                "status": "finished",
                "case_key": "dc_clos__link_down__s",
                "trial_id": "dc_clos__link_down__s__t01",
                "trial_index": 1,
                "scenario_name": "dc_clos",
                "agent_type": "byo.langgraph",
                "model": "gpt-test",
                "start_time": "2026-01-01T12:00:00",
                "end_time": "2026-01-01T12:05:00",
                "problem_names": ["link_down"],
                "benchmark_fingerprint": json.dumps(
                    {
                        "scenario": "dc_clos",
                        "problem": "link_down",
                        "inject": {"host_name": "leaf0", "intf_name": "eth1"},
                    }
                ),
            },
        )
        summary = summarize_session_dir(trial)
        assert summary is not None
        assert summary.is_benchmark is True
        assert summary.inject_params == {"host_name": "leaf0", "intf_name": "eth1"}
        assert summary.benchmark_id == "nika-pilot"
        assert summary.benchmark_version == "0.2.0"
        assert summary.benchmark_split == "dev"
        assert summary.benchmark_run_id == "job-abc"
        assert summary.benchmark_label == "nika-pilot@0.2.0"
        assert summary.trial_index == 1

        from nika.inspect.catalog import aggregate_benchmark_runs

        runs = aggregate_benchmark_runs([summary])
        assert len(runs) == 1
        assert runs[0].label == "nika-pilot@0.2.0"
        assert runs[0].session_count == 1

    def test_healthy_baseline_uses_shared_failure_label(self, tmp_path: Path) -> None:
        trial = tmp_path / "bench-run" / "trials" / "dc_clos__healthy__s__t01"
        trial.mkdir(parents=True)
        _write_json(
            trial / "run.json",
            {
                "session_id": "dc_clos__healthy__s__t01",
                "status": "finished",
                "case_key": "dc_clos__healthy__s",
                "trial_index": 1,
                "scenario_name": "dc_clos",
                "scenario_topo_size": "s",
                "problem_names": ["healthy"],
                "start_time": "2026-01-01T12:00:00",
                "end_time": "2026-01-01T12:05:00",
            },
        )
        summary = summarize_session_dir(trial)
        assert summary is not None
        assert summary.problem_names == ["healthy"]
        assert summary.scenario_name == "dc_clos"


class TestLiveProgress:
    def test_list_skips_corrupt_and_filters_status(self, tmp_path: Path) -> None:
        from nika.inspect.live_progress import list_benchmark_progress
        from nika.workflows.benchmark.run_progress import write_progress

        runs_dir = tmp_path / "benchmark_runs"
        job = tmp_path / "results" / "job-a"
        job.mkdir(parents=True)
        write_progress(
            "run-live",
            result_dir=job,
            status="running",
            total_trials=10,
            completed_trials=2,
            pending_trials=8,
            benchmark_id="nika-bench",
            version="0.2.0",
            agent_type="byo.langgraph",
            model="test-model",
            runs_dir=runs_dir,
        )
        write_progress(
            "run-done",
            result_dir=tmp_path / "results" / "job-b",
            status="finished",
            total_trials=3,
            completed_trials=3,
            pending_trials=0,
            runs_dir=runs_dir,
        )
        (runs_dir / "broken.json").write_text("{not-json", encoding="utf-8")
        (runs_dir / "empty.json").write_text("{}\n", encoding="utf-8")

        running = list_benchmark_progress(runs_dir=runs_dir, status="running")
        assert len(running) == 1
        assert running[0].run_id == "run-live"
        assert running[0].completed_trials == 2
        assert running[0].benchmark_id == "nika-bench"

        all_runs = list_benchmark_progress(runs_dir=runs_dir, status=None)
        assert {r.run_id for r in all_runs} == {"run-live", "run-done"}

    def test_path_overlap_matches_job_and_descendants(self, tmp_path: Path) -> None:
        from nika.inspect.live_progress import list_benchmark_progress
        from nika.workflows.benchmark.run_progress import write_progress

        runs_dir = tmp_path / "benchmark_runs"
        job = (tmp_path / "results" / "job-a").resolve()
        job.mkdir(parents=True)
        write_progress(
            "run-live",
            result_dir=job,
            status="running",
            total_trials=4,
            completed_trials=1,
            pending_trials=3,
            runs_dir=runs_dir,
        )

        assert len(list_benchmark_progress(runs_dir=runs_dir, under=job)) == 1
        assert (
            len(list_benchmark_progress(runs_dir=runs_dir, under=job / "trials")) == 1
        )
        parent = tmp_path / "results"
        assert len(list_benchmark_progress(runs_dir=runs_dir, under=parent)) == 1
        other = tmp_path / "results" / "other"
        other.mkdir()
        assert list_benchmark_progress(runs_dir=runs_dir, under=other) == []

    def test_api_benchmark_progress(self, tmp_path: Path, monkeypatch) -> None:
        from nika.workflows.benchmark.run_progress import write_progress

        runs_dir = tmp_path / "benchmark_runs"
        job = tmp_path / "job"
        job.mkdir()
        write_progress(
            "api-run",
            result_dir=job,
            status="running",
            total_trials=5,
            completed_trials=1,
            pending_trials=4,
            runs_dir=runs_dir,
        )
        monkeypatch.setattr("nika.inspect.live_progress.BENCHMARK_RUNS_DIR", runs_dir)

        app = create_inspect_app(results_root=job)
        client = TestClient(app)
        resp = client.get("/api/benchmark-progress")
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 1
        assert body["runs"][0]["run_id"] == "api-run"
        assert body["runs"][0]["completed_trials"] == 1

        # Unrelated under path → empty
        other = tmp_path / "other"
        other.mkdir()
        empty = client.get(
            "/api/benchmark-progress", params={"under": str(other.resolve())}
        )
        assert empty.status_code == 200
        assert empty.json()["total"] == 0


class TestDeleteSessionResult:
    def test_deletes_finished_session(self, tmp_path: Path) -> None:
        from nika.inspect.catalog import delete_session_result

        root = tmp_path / "results"
        trial = root / "trials" / "case__t01"
        trial.mkdir(parents=True)
        _write_json(
            trial / "run.json",
            {"session_id": "case__t01", "status": "finished"},
        )
        (trial / "messages.jsonl").write_text("{}\n", encoding="utf-8")
        deleted = delete_session_result(trial, results_root=root)
        assert deleted == trial.resolve()
        assert not trial.exists()

    def test_refuses_running_session(self, tmp_path: Path) -> None:
        from nika.inspect.catalog import delete_session_result

        root = tmp_path / "results"
        trial = root / "sess"
        trial.mkdir(parents=True)
        _write_json(trial / "run.json", {"session_id": "sess", "status": "running"})
        with pytest.raises(ValueError, match="running"):
            delete_session_result(trial, results_root=root)
        assert trial.is_dir()

    def test_refuses_path_outside_results_root(self, tmp_path: Path) -> None:
        from nika.inspect.catalog import delete_session_result

        root = tmp_path / "results"
        root.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        _write_json(outside / "run.json", {"session_id": "x", "status": "finished"})
        with pytest.raises(ValueError, match="outside"):
            delete_session_result(outside, results_root=root)

    def test_api_delete(self, tmp_path: Path) -> None:
        root = tmp_path / "results"
        trial = root / "done"
        trial.mkdir(parents=True)
        _write_json(
            trial / "run.json",
            {
                "session_id": "done",
                "status": "finished",
                "scenario_name": "dc_clos",
                "start_time": "2026-01-01T12:00:00",
                "end_time": "2026-01-01T12:05:00",
            },
        )
        app = create_inspect_app(results_root=root)
        client = TestClient(app)
        resp = client.delete("/api/sessions/done")
        assert resp.status_code == 200
        assert resp.json()["deleted"] is True
        assert not trial.exists()
        missing = client.get("/api/sessions/done")
        assert missing.status_code == 404


class TestViewApi:
    def test_api_smoke(self, fixture_root: Path) -> None:
        app = create_inspect_app(results_root=fixture_root)
        client = TestClient(app)

        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        roots = client.get("/api/roots")
        assert roots.status_code == 200
        roots_body = roots.json()
        assert roots_body["base_root"] == str(fixture_root.resolve())
        assert roots_body["selected_root"] == "."
        assert any(r["id"] == "." for r in roots_body["roots"])

        browse = client.get("/api/browse")
        assert browse.status_code == 200
        browse_body = browse.json()
        assert browse_body["path"] == str(fixture_root.resolve())
        assert isinstance(browse_body["entries"], list)

        listed = client.get("/api/sessions")
        assert listed.status_code == 200
        body = listed.json()
        assert body["total"] == 2

        sid = "20260101-120000-abc123"
        detail = client.get(f"/api/sessions/{sid}")
        assert detail.status_code == 200
        assert detail.json()["scenario_name"] == "dc_clos"

        timeline = client.get(f"/api/sessions/{sid}/timeline")
        assert timeline.status_code == 200
        events = timeline.json()["events"]
        assert events[0]["event"] == "env_start"
        titles = [e["event"] for e in events]
        assert "failure_injected" in titles
        assert "tool_start" in titles
        # Injection precedes first tool call.
        assert titles.index("failure_injected") < titles.index("tool_start")

        scores = client.get(f"/api/sessions/{sid}/scores")
        assert scores.status_code == 200
        payload = scores.json()
        assert payload["eval_metrics"]["rca_f1"] == 1.0
        assert payload["ground_truth"]["is_anomaly"] is True
        assert payload["submission"]["is_anomaly"] is True

        raw = client.get(f"/api/sessions/{sid}/raw/run.json")
        assert raw.status_code == 200
        assert raw.json()["data"]["session_id"] == sid

        missing = client.get("/api/sessions/does-not-exist")
        assert missing.status_code == 404


class TestFullEventApi:
    def test_truncated_event_loads_in_full(self, tmp_path: Path) -> None:
        session = tmp_path / "20260101-120000-long01"
        session.mkdir()
        _write_json(
            session / "run.json",
            {"session_id": session.name, "status": "finished"},
        )
        long_text = "x" * 10_000
        _write_jsonl(
            session / "messages.jsonl",
            [
                {"timestamp": "2026-01-01T12:00:00", "event": "llm_end", "text": "ok"},
                {
                    "timestamp": "2026-01-01T12:00:01",
                    "event": "llm_end",
                    "text": long_text,
                },
            ],
        )
        client = TestClient(create_inspect_app(results_root=tmp_path))

        events = client.get(f"/api/sessions/{session.name}/messages").json()["events"]
        assert [e["truncated"] for e in events] == [False, True]
        assert "chars total" in events[1]["raw"]["text"]

        full = client.get(f"/api/sessions/{session.name}/events/agent-1")
        assert full.status_code == 200
        assert full.json()["raw"]["text"] == long_text
        assert full.json()["truncated"] is False

        missing = client.get(f"/api/sessions/{session.name}/events/agent-9")
        assert missing.status_code == 404
        bad = client.get(f"/api/sessions/{session.name}/events/bogus")
        assert bad.status_code == 404


class TestBindHost:
    def test_allows_loopback_and_all_interfaces(self) -> None:
        from nika.inspect.serve import validate_bind_host

        assert validate_bind_host("127.0.0.1") == "127.0.0.1"
        assert validate_bind_host("0.0.0.0") == "0.0.0.0"
        assert validate_bind_host("::") == "::"
        assert validate_bind_host("LocalHost") == "localhost"

    def test_rejects_specific_interface_ip(self) -> None:
        from nika.inspect.serve import validate_bind_host

        with pytest.raises(ValueError, match="not a specific interface IP"):
            validate_bind_host("192.168.1.10")


class TestBackgroundInspect:
    def test_start_inspect_background_serves_and_is_idempotent(
        self, tmp_path: Path
    ) -> None:
        import nika.inspect.serve as serve
        import urllib.request

        # Isolate module globals so other tests / prior runs do not collide.
        with serve._background_lock:
            if serve._background_server is not None:
                serve._background_server.should_exit = True
            serve._background_url = None
            serve._background_server = None

        url = serve.start_inspect_background(result_dir=tmp_path, port=0)
        assert url.startswith("http://127.0.0.1:")
        assert url.endswith("/")
        assert serve.start_inspect_background(result_dir=tmp_path, port=0) == url

        with urllib.request.urlopen(url + "api/sessions", timeout=2) as resp:
            assert resp.status == 200
            payload = json.loads(resp.read().decode())
        assert "sessions" in payload

        assert serve._background_server is not None
        serve._background_server.should_exit = True
        with serve._background_lock:
            serve._background_url = None
            serve._background_server = None


class TestSingletonLock:
    def test_second_acquire_fails_with_running_url(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import nika.inspect.serve as serve

        monkeypatch.setattr(serve, "_SINGLETON_LOCK_PATH", tmp_path / "inspect.lock")

        handle = serve._acquire_singleton_lock()
        serve._write_lock_info(
            handle,
            host="127.0.0.1",
            port=7580,
            url="http://127.0.0.1:7580/",
            results_root=tmp_path,
        )

        with pytest.raises(
            ValueError, match=r"already running at http://127\.0\.0\.1:7580/"
        ):
            serve._acquire_singleton_lock()

        serve._release_singleton_lock(handle)

    def test_lock_is_reusable_after_release(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import nika.inspect.serve as serve

        monkeypatch.setattr(serve, "_SINGLETON_LOCK_PATH", tmp_path / "inspect.lock")

        first = serve._acquire_singleton_lock()
        serve._release_singleton_lock(first)

        second = serve._acquire_singleton_lock()
        serve._release_singleton_lock(second)

    def test_serve_inspect_errors_when_already_locked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import nika.inspect.serve as serve

        monkeypatch.setattr(serve, "_SINGLETON_LOCK_PATH", tmp_path / "inspect.lock")
        held = serve._acquire_singleton_lock()
        serve._write_lock_info(
            held,
            host="127.0.0.1",
            port=7580,
            url="http://127.0.0.1:7580/",
            results_root=tmp_path,
        )

        with pytest.raises(ValueError, match="Another nika inspect dashboard"):
            serve.serve_inspect(
                result_dir=tmp_path, port=serve.DEFAULT_PORT, open_browser=False
            )

        serve._release_singleton_lock(held)

    def test_explicit_port_skips_lock_and_never_falls_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import socket

        import nika.inspect.serve as serve

        monkeypatch.setattr(serve, "_SINGLETON_LOCK_PATH", tmp_path / "inspect.lock")
        held = serve._acquire_singleton_lock()
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            port = busy.getsockname()[1]
            # The default dashboard's lock does not block another port, and a
            # busy explicit port errors instead of moving elsewhere.
            with pytest.raises(ValueError, match=f"Port {port} is already in use"):
                serve.serve_inspect(result_dir=tmp_path, port=port, open_browser=False)
        serve._release_singleton_lock(held)


class TestCatalogSafety:
    def test_find_session_dir_rejects_path_escape(self, tmp_path: Path) -> None:
        from nika.inspect.catalog import find_session_dir

        root = tmp_path / "results"
        root.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        _write_json(outside / "run.json", {"session_id": "leak", "status": "finished"})

        assert find_session_dir("../outside", results_root=root) is None
        assert find_session_dir(str(outside), results_root=root) is None

    def test_resolve_results_selection_allows_symlink_child(
        self, tmp_path: Path
    ) -> None:
        from nika.inspect.catalog import (
            list_selectable_roots,
            resolve_results_selection,
        )

        base = tmp_path / "results"
        base.mkdir()
        outside = tmp_path / "outside-run"
        trial = outside / "sess"
        trial.mkdir(parents=True)
        _write_json(trial / "run.json", {"session_id": "sess", "status": "finished"})
        (base / "linked").symlink_to(outside)

        roots = list_selectable_roots(base)
        assert any(r["id"] == "linked" for r in roots)
        assert any(r["path"].endswith("/results/linked") for r in roots)

        selected = resolve_results_selection(base, "linked")
        assert selected == base / "linked"
        assert selected.is_dir()

        with pytest.raises(ValueError, match="Invalid results folder"):
            resolve_results_selection(base, "../outside-run")

    def test_resolve_results_selection_nested_and_absolute(
        self, tmp_path: Path
    ) -> None:
        from nika.inspect.catalog import resolve_results_selection

        base = tmp_path / "results"
        nested = base / "run-a" / "trials"
        nested.mkdir(parents=True)
        other = tmp_path / "other-results"
        other.mkdir()

        assert resolve_results_selection(base, "run-a/trials") == nested
        assert resolve_results_selection(base, str(other)) == other.resolve()
        with pytest.raises(ValueError, match="not found"):
            resolve_results_selection(base, str(tmp_path / "missing"))


class TestTimelineMergeAware:
    def test_merge_mixed_naive_and_aware_timestamps(self) -> None:
        nika = [
            CanonicalTraceEvent(
                id="nika-0",
                timestamp="2026-09-10T01:16:14+00:00",
                source="nika",
                kind="lifecycle",
                title="agent_start",
                event="agent_start",
            )
        ]
        agent = [
            CanonicalTraceEvent(
                id="agent-0",
                timestamp="2026-09-10T01:16:15",
                source="agent",
                kind="llm",
                title="llm",
                event="llm_start",
            )
        ]
        merged = merge_timelines(agent, nika)
        assert [e.id for e in merged] == ["nika-0", "agent-0"]


def _finished_session(path: Path, session_id: str) -> Path:
    path.mkdir(parents=True)
    _write_json(path / "run.json", {"session_id": session_id, "status": "finished"})
    return path


class TestAccessPolicy:
    def test_loopback_bind_rejects_foreign_host_header(self, tmp_path: Path) -> None:
        app = create_inspect_app(results_root=tmp_path, bind_host="127.0.0.1")
        client = TestClient(app, base_url="http://127.0.0.1:7580")
        assert client.get("/api/health").status_code == 200
        rebound = client.get("/api/health", headers={"host": "evil.example:7580"})
        assert rebound.status_code == 403

    def test_cross_origin_delete_refused(self, tmp_path: Path) -> None:
        trial = _finished_session(tmp_path / "done", "done")
        client = TestClient(create_inspect_app(results_root=tmp_path))
        resp = client.delete(
            "/api/sessions/done", headers={"origin": "http://evil.example"}
        )
        assert resp.status_code == 403
        assert trial.is_dir()

    def test_all_interfaces_bind_is_read_only_and_rooted(self, tmp_path: Path) -> None:
        root = tmp_path / "results"
        trial = _finished_session(root / "done", "done")
        outside = tmp_path / "outside"
        outside.mkdir()
        client = TestClient(create_inspect_app(results_root=root, bind_host="0.0.0.0"))
        assert client.delete("/api/sessions/done").status_code == 403
        assert trial.is_dir()
        assert (
            client.get("/api/browse", params={"path": str(outside)}).status_code == 400
        )
        assert (
            client.get("/api/sessions", params={"root": str(outside)}).status_code
            == 400
        )

    def test_job_dir_is_not_a_session(self, tmp_path: Path) -> None:
        job = tmp_path / "job"
        _finished_session(job / "trials" / "t1", "t1")
        _write_json(job / "run.json", {"run_id": "job", "status": "finished"})
        client = TestClient(create_inspect_app(results_root=tmp_path))
        assert client.get("/api/sessions/job").status_code == 404
        assert client.delete("/api/sessions/job").status_code == 404
        assert (job / "trials" / "t1").is_dir()

    def test_ambiguous_bare_id_conflicts(self, tmp_path: Path) -> None:
        _finished_session(tmp_path / "a" / "x", "same")
        _finished_session(tmp_path / "b" / "y", "same")
        client = TestClient(create_inspect_app(results_root=tmp_path))
        assert client.delete("/api/sessions/same").status_code == 409
        assert (tmp_path / "a" / "x").is_dir() and (tmp_path / "b" / "y").is_dir()


class TestTolerantParsing:
    def test_odd_fields_and_partial_writes_do_not_fail(self, tmp_path: Path) -> None:
        trial = _finished_session(tmp_path / "live", "live")
        rows = [
            {"event": "llm_start", "timestamp": 1756720800, "phase": {"n": 1}},
            {"event": "tool_error", "tool": {"name": "t"}, "error": {}},
        ]
        body = (
            "\n".join(json.dumps(r) for r in rows).encode() + b'\n{"event": "x\xe2\x82'
        )
        (trial / "messages.jsonl").write_bytes(body)
        (trial / "eval_metrics.json").write_text('{"a":', encoding="utf-8")
        client = TestClient(create_inspect_app(results_root=tmp_path))
        timeline = client.get("/api/sessions/live/timeline")
        assert timeline.status_code == 200
        first = timeline.json()["events"][0]
        assert first["timestamp"].startswith("2025-09-01T10:00:00")
        assert first["phase"] is None
        assert client.get("/api/sessions/live/raw/messages.jsonl").status_code == 200
        assert client.get("/api/sessions/live/raw/eval_metrics.json").status_code == 200


class TestRunningSessionArtifacts:
    def test_ground_truth_and_scores_visible_while_running(
        self, tmp_path: Path
    ) -> None:
        trial = tmp_path / "live"
        trial.mkdir()
        _write_json(trial / "run.json", {"session_id": "live", "status": "running"})
        _write_json(trial / "ground_truth.json", {"root_causes": ["secret"]})
        _write_json(trial / "eval_metrics.json", {"rca_f1": 1.0})
        client = TestClient(create_inspect_app(results_root=tmp_path))

        raw = client.get("/api/sessions/live/raw/ground_truth.json")
        assert raw.json()["data"] == {"root_causes": ["secret"]}
        scores = client.get("/api/sessions/live/scores").json()
        assert scores["ground_truth"] == {"root_causes": ["secret"]}
        assert scores["eval_metrics"] == {"rca_f1": 1.0}
        assert client.get("/api/sessions/live").json()["rca_f1"] == 1.0


class TestRawFiles:
    def test_lists_text_files_from_disk_known_first(self, tmp_path: Path) -> None:
        trial = _finished_session(tmp_path / "s", "s")
        _write_json(trial / "sandbox_manifest.json", {"image": "x"})
        _write_jsonl(trial / "messages.jsonl", [{"event": "llm_end"}])
        (trial / "notes.md").write_text("# hi\n", encoding="utf-8")
        (trial / "capture.pcap").write_bytes(b"\x00")
        (trial / ".hidden.json").write_text("{}", encoding="utf-8")
        (trial / "sub").mkdir()
        _write_json(trial / "sub" / "inner.json", {})
        outside = tmp_path / "secret.json"
        _write_json(outside, {"k": 1})
        (trial / "escape.json").symlink_to(outside)
        client = TestClient(create_inspect_app(results_root=tmp_path))

        files = client.get("/api/sessions/s/files").json()["files"]
        names = [f["name"] for f in files]
        assert names == [
            "run.json",
            "messages.jsonl",
            "notes.md",
            "sandbox_manifest.json",
        ]
        assert all(f["size"] > 0 for f in files)

        md = client.get("/api/sessions/s/raw/notes.md").json()
        assert md["data"] == "# hi\n" and md["truncated"] is False
        for name in ("escape.json", "capture.pcap", ".hidden.json", "missing.json"):
            assert client.get(f"/api/sessions/s/raw/{name}").status_code == 404

    def test_large_jsonl_cut_on_a_line_boundary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from nika.inspect import catalog

        trial = _finished_session(tmp_path / "s", "s")
        _write_jsonl(trial / "messages.jsonl", [{"i": i} for i in range(100)])
        monkeypatch.setattr(catalog, "RAW_MAX_BYTES", 50)
        client = TestClient(create_inspect_app(results_root=tmp_path))

        body = client.get("/api/sessions/s/raw/messages.jsonl").json()
        assert body["truncated"] is True
        assert body["data"] == [{"i": i} for i in range(len(body["data"]))]
        assert 0 < len(body["data"]) < 100


class TestSymlinkedSessionKey:
    def test_key_under_symlinked_child_resolves_without_scan(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from nika.inspect import catalog

        base = tmp_path / "results"
        base.mkdir()
        outside = tmp_path / "elsewhere"
        _finished_session(outside / "run1" / "sess", "sess")
        (base / "linked").symlink_to(outside)

        def _no_scan(_root):
            raise AssertionError("session key lookup must not scan the tree")

        monkeypatch.setattr(catalog, "iter_session_dirs", _no_scan)
        found = catalog.find_session_dir("linked/run1/sess", results_root=base)
        assert found == base.absolute() / "linked" / "run1" / "sess"


class TestTrajectorySearch:
    def test_search_matches_full_records_case_insensitively(
        self, fixture_root: Path
    ) -> None:
        client = TestClient(create_inspect_app(results_root=fixture_root))
        sid = "20260101-120000-abc123"

        found = client.get(f"/api/sessions/{sid}/search", params={"q": "PC2"})
        assert found.status_code == 200
        assert found.json()["event_ids"] == ["agent-1", "agent-2"]
        nika = client.get(f"/api/sessions/{sid}/search", params={"q": "lab deployed"})
        assert nika.json()["event_ids"] == ["nika-0"]

    def test_search_never_reads_answer_key(self, fixture_root: Path) -> None:
        client = TestClient(create_inspect_app(results_root=fixture_root))
        sid = "20260101-120000-abc123"
        hidden = client.get(f"/api/sessions/{sid}/search", params={"q": "s1/eth1"})
        assert hidden.json()["event_ids"] == []


class TestAnnotations:
    def test_round_trip_tags_feed_summary_facets_and_filter(
        self, tmp_path: Path
    ) -> None:
        trial = _finished_session(tmp_path / "done", "done")
        _finished_session(tmp_path / "other", "other")
        client = TestClient(create_inspect_app(results_root=tmp_path))
        assert client.get("/api/sessions/done/annotations").json() == {"tags": []}

        # Legacy files may still carry ``comments``; they are dropped on save.
        doc = {
            "tags": [" wrong-localization ", "wrong-localization", ""],
            "comments": [{"id": "c1", "event_id": "agent-3", "text": "missed BGP"}],
        }
        saved = client.put("/api/sessions/done/annotations", json=doc)
        assert saved.status_code == 200
        assert saved.json()["tags"] == ["wrong-localization"]
        on_disk = json.loads((trial / "annotations.json").read_text(encoding="utf-8"))
        assert on_disk == {"tags": ["wrong-localization"]}

        listed = client.get("/api/sessions").json()
        assert listed["facets"]["tags"] == ["wrong-localization"]
        tagged = client.get("/api/sessions", params={"tag": "wrong-localization"})
        assert [s["session_id"] for s in tagged.json()["sessions"]] == ["done"]
        searched = client.get("/api/sessions", params={"q": "wrong-local"})
        assert [s["session_id"] for s in searched.json()["sessions"]] == ["done"]

        bad = client.put("/api/sessions/done/annotations", json={"tags": "x"})
        assert bad.status_code == 400

    def test_writes_refused_remote_cross_origin_and_running(
        self, tmp_path: Path
    ) -> None:
        _finished_session(tmp_path / "done", "done")
        live = tmp_path / "live"
        live.mkdir()
        _write_json(live / "run.json", {"session_id": "live", "status": "running"})
        doc = {"tags": ["x"]}

        remote = TestClient(create_inspect_app(results_root=tmp_path, bind_host="::"))
        assert remote.put("/api/sessions/done/annotations", json=doc).status_code == 403
        local = TestClient(create_inspect_app(results_root=tmp_path))
        cross = local.put(
            "/api/sessions/done/annotations",
            json=doc,
            headers={"origin": "http://evil.example"},
        )
        assert cross.status_code == 403
        assert local.put("/api/sessions/live/annotations", json=doc).status_code == 409
        assert not (tmp_path / "done" / "annotations.json").exists()
        assert not (live / "annotations.json").exists()


class TestLlmRequestStats:
    """Server-side LLM request wall times mirror the Timeline ledger."""

    @staticmethod
    def _agent(ts: str, event: str, **extra: object) -> dict:
        return {
            "timestamp": f"2026-01-01T12:{ts}+00:00",
            "phase": "diagnosis",
            "event": event,
            **extra,
        }

    def test_pairs_retries_and_superseded_starts(self) -> None:
        from nika.inspect.adapters import adapt_agent_event, llm_request_durations

        rows = [
            # run_id pairing: 10 s request.
            self._agent("00:00", "llm_start", run_id="a"),
            self._agent("00:10", "llm_end", run_id="a"),
            # HTTP retry inside one run: two attempts (5 s failed, 7 s ok).
            self._agent("00:10", "llm_start", run_id="b"),
            self._agent("00:15", "llm_retry", run_id="b", error="timeout"),
            self._agent("00:22", "llm_end", run_id="b"),
            # Start without an end, superseded by the next start 3 s later.
            self._agent("00:22", "llm_start"),
            self._agent("00:25", "llm_start"),
            self._agent("00:31", "llm_end"),
            # Codex turn bookends: 4 s.
            self._agent("00:31", "turn.started"),
            self._agent("00:35", "turn.completed"),
            # Trailing unfinished request contributes nothing.
            self._agent("00:35", "llm_start", run_id="z"),
        ]
        events = [adapt_agent_event(r, index=i) for i, r in enumerate(rows)]
        assert llm_request_durations(events) == [
            10_000,
            5_000,
            7_000,
            3_000,
            6_000,
            4_000,
        ]

    def test_claude_response_counts_once(self, tmp_path: Path) -> None:
        from nika.inspect.adapters import llm_request_durations, load_agent_events

        def assistant(ts: str, block: dict) -> dict:
            return {
                "timestamp": f"2026-01-01T12:{ts}+00:00",
                "event": "assistant",
                "claude_event": {
                    "type": "assistant",
                    "message": {"id": "m1", "content": [block]},
                },
            }

        _write_jsonl(
            tmp_path / "messages.jsonl",
            [
                {
                    "timestamp": "2026-01-01T12:00:00+00:00",
                    "event": "system",
                    "claude_event": {"type": "system", "subtype": "init"},
                },
                assistant("00:03", {"type": "thinking", "thinking": "plan"}),
                assistant("00:05", {"type": "text", "text": "done"}),
            ],
        )
        assert llm_request_durations(load_agent_events(tmp_path)) == [5_000]

    def test_endpoint_returns_stats_per_key(self, tmp_path: Path) -> None:
        session = _finished_session(tmp_path / "s1", "s1")
        _write_jsonl(
            session / "messages.jsonl",
            [
                self._agent("00:00", "llm_start", run_id="a"),
                self._agent("00:10", "llm_end", run_id="a"),
                self._agent("00:10", "llm_start", run_id="b"),
                self._agent("00:12", "llm_end", run_id="b"),
            ],
        )
        client = TestClient(create_inspect_app(results_root=tmp_path))
        res = client.post("/api/llm-stats", json={"keys": ["s1", "missing"]})
        assert res.status_code == 200
        assert res.json() == {
            "stats": {
                "s1": {
                    "n": 2,
                    "sum_ms": 12_000.0,
                    "min_ms": 2_000.0,
                    "max_ms": 10_000.0,
                }
            }
        }
        assert client.post("/api/llm-stats", json={"keys": "s1"}).status_code == 400


def test_timeline_places_lab_host_rows_on_the_host_clock(tmp_path: Path) -> None:
    """A lab restored from a VM snapshot runs behind; its rows must not jump back."""
    from nika.inspect.timeline import build_session_timeline

    (tmp_path / "run.json").write_text(json.dumps({"remote_clock_offset_sec": 3600}))
    nika = [
        {
            "timestamp": "2026-10-14T12:00:10+00:00",
            "event": "failure_inject_complete",
            "origin": "remote",
        },
        {"timestamp": "2026-10-14T13:00:20+00:00", "event": "agent_start"},
    ]
    messages = [
        {
            "timestamp": "2026-10-14T13:00:30+00:00",
            "phase": "diagnosis",
            "event": "agent_start",
        },
        {
            "timestamp": "2026-10-14T12:01:00+00:00",
            "phase": "diagnosis",
            "event": "diagnosis_frozen",
            "origin": "remote",
            "report": "r",
        },
    ]
    for name, rows in (("nika.jsonl", nika), ("messages.jsonl", messages)):
        (tmp_path / name).write_text("".join(json.dumps(r) + "\n" for r in rows))

    order = [(e.source, e.event) for e in build_session_timeline(tmp_path)]
    assert order.index(("nika", "failure_inject_complete")) < order.index(
        ("nika", "agent_start")
    )
    assert order[-1][1] == "diagnosis_frozen"  # 12:01 lab = 13:01 host
    frozen = [
        e for e in build_session_timeline(tmp_path) if e.event == "diagnosis_frozen"
    ]
    assert frozen[0].raw["lab_timestamp"] == "2026-10-14T12:01:00+00:00"
