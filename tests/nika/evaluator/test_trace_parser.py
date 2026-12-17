from __future__ import annotations

import json
from pathlib import Path

import pytest

from nika.agents.sandbox.model_calls import ModelCallLog
from nika.evaluation.trace_parser import AgentTraceParser

pytestmark = pytest.mark.unit


def _write_trace(tmp_path: Path, entries: list[dict]) -> str:
    path = tmp_path / "messages.jsonl"
    path.write_text(
        "".join(json.dumps(entry) + "\n" for entry in entries),
        encoding="utf-8",
    )
    return str(path)


class TraceParserTest:
    @pytest.mark.parametrize(
        "output",
        [
            "[TIMEOUT] Command 'show route' on 'r1' exceeded 10s.",
            "partial output\n[TIMEOUT] Device command exceeded its ten-second timeout",
            [
                {"type": "text", "text": "partial output"},
                {
                    "type": "text",
                    "text": "[TIMEOUT] Device command exceeded its ten-second timeout",
                },
            ],
        ],
    )
    def test_tool_end_with_timeout_counts_as_error(
        self, tmp_path: Path, output
    ) -> None:
        trace = _write_trace(
            tmp_path,
            [
                {"phase": "diagnosis", "event": "tool_start"},
                {"phase": "diagnosis", "event": "tool_end", "output": output},
                {"phase": "diagnosis", "event": "tool_start"},
                {
                    "phase": "diagnosis",
                    "event": "tool_end",
                    "output": "Help text mentions [TIMEOUT] Device command exceeded its ten-second timeout.",
                },
            ],
        )
        metrics = AgentTraceParser(trace_path=trace).parse_trace()
        assert metrics["tool_calls"] == 2
        assert metrics["tool_errors"] == 1

    def test_host_trace_counts_old_timeout_records_once(self, tmp_path: Path) -> None:
        trace = _write_trace(tmp_path, [{"phase": "diagnosis", "event": "tool_error"}])
        rows = [
            {
                "phase": "diagnosis",
                "is_error": False,
                "output": "[TIMEOUT] Command 'x' on 'r1' exceeded 10s.",
            },
            {
                "phase": "diagnosis",
                "is_error": True,
                "output": "[TIMEOUT] Device command exceeded its ten-second timeout",
            },
            {"phase": "diagnosis", "is_error": False, "output": "ok"},
            {
                "phase": "submission",
                "is_error": False,
                "output": "[TIMEOUT] Command 'y' on 'r1' exceeded 10s.",
            },
        ]
        (tmp_path / "tool_calls.jsonl").write_text(
            "\n".join(map(json.dumps, rows)), encoding="utf-8"
        )
        metrics = AgentTraceParser(trace_path=trace).parse_trace()
        assert metrics["tool_calls"] == 3
        assert metrics["tool_errors"] == 2

    def test_timeout_in_cli_transcripts_counts_as_tool_error(
        self, tmp_path: Path
    ) -> None:
        timeout = {"type": "text", "text": "[TIMEOUT] Command timed out"}
        trace = _write_trace(
            tmp_path,
            [
                {
                    "phase": "diagnosis",
                    "event": "item.completed",
                    "codex_event": {
                        "item": {
                            "type": "mcp_tool_call",
                            "status": "completed",
                            "result": {"content": [timeout]},
                        }
                    },
                },
                {
                    "phase": "diagnosis",
                    "event": "user",
                    "claude_event": {
                        "message": {
                            "content": [{"type": "tool_result", "content": [timeout]}]
                        }
                    },
                },
            ],
        )
        assert AgentTraceParser(trace_path=trace).parse_trace()["tool_errors"] == 2

    def test_claude_replies_without_message_ids_leave_steps_unknown(
        self, tmp_path: Path
    ) -> None:
        path = _write_trace(
            tmp_path,
            [
                {
                    "phase": "diagnosis",
                    "event": "assistant",
                    "claude_event": {
                        "type": "assistant",
                        "message": {
                            "content": [
                                {"type": "tool_use", "name": "ping_pair"},
                                {"type": "tool_use", "name": "frr_show_ip_route"},
                            ]
                        },
                    },
                },
                {
                    "phase": "diagnosis",
                    "event": "result",
                    "claude_event": {
                        "is_error": False,
                        "num_turns": 41,
                        "usage": {
                            "input_tokens": 16262,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 107648,
                            "output_tokens": 11272,
                        },
                    },
                },
                {
                    "phase": "submission",
                    "event": "result",
                    "claude_event": {
                        "is_error": False,
                        "num_turns": 4,
                        "usage": {
                            "input_tokens": 100,
                            "cache_read_input_tokens": 50,
                            "output_tokens": 20,
                        },
                    },
                },
            ],
        )
        metrics = AgentTraceParser(trace_path=path).parse_trace()
        assert metrics["steps"] is None
        assert metrics["in_tokens"] == 16262 + 107648
        assert metrics["out_tokens"] == 11272
        assert metrics["tool_calls"] == 2

    def test_historical_claude_max_turns_result_keeps_usage(
        self, tmp_path: Path
    ) -> None:
        path = _write_trace(
            tmp_path,
            [
                {
                    "phase": "diagnosis",
                    "event": "result",
                    "claude_event": {
                        "is_error": True,
                        "subtype": "error_max_turns",
                        "num_turns": 4,
                        "usage": {"input_tokens": 30, "output_tokens": 6},
                    },
                },
                {
                    "phase": "diagnosis",
                    "event": "result",
                    "claude_event": {
                        "is_error": True,
                        "subtype": "success",
                        "num_turns": 1,
                        "usage": {"input_tokens": 0, "output_tokens": 0},
                    },
                },
            ],
        )
        metrics = AgentTraceParser(trace_path=path).parse_trace()
        assert metrics["steps"] is None
        assert metrics["in_tokens"] == 30
        assert metrics["out_tokens"] == 6

    def test_claude_counts_distinct_main_agent_replies_without_proxy(
        self, tmp_path: Path
    ) -> None:
        # Issue #398: three replies, one with four parallel tool calls; Claude
        # Code reports num_turns=7 and the session has no proxy log.
        def reply(message_id: str, block: dict) -> dict:
            return {
                "phase": "diagnosis",
                "event": "assistant",
                "claude_event": {
                    "type": "assistant",
                    "message": {"id": message_id, "content": [block]},
                },
            }

        def tool_use(name: str) -> dict:
            return {"type": "tool_use", "name": name}

        path = _write_trace(
            tmp_path,
            [
                reply("msg_1", {"type": "text", "text": "Checking."}),
                reply("msg_1", tool_use("get_reachability")),
                *(reply("msg_2", tool_use(f"ping_{i}")) for i in range(4)),
                reply("msg_3", {"type": "text", "text": "Done."}),
                {
                    "phase": "diagnosis",
                    "event": "result",
                    "claude_event": {
                        "is_error": False,
                        "num_turns": 7,
                        "usage": {"input_tokens": 10, "output_tokens": 4},
                    },
                },
            ],
        )
        metrics = AgentTraceParser(trace_path=path).parse_trace()
        assert metrics["steps"] == 3
        assert metrics["tool_calls"] == 5

    def test_claude_excludes_sub_agent_replies_without_proxy(
        self, tmp_path: Path
    ) -> None:
        def reply(message_id: str, parent: str | None = None) -> dict:
            claude_event: dict = {
                "type": "assistant",
                "message": {"id": message_id, "content": []},
            }
            if parent:
                claude_event["parent_tool_use_id"] = parent
            return {
                "phase": "diagnosis",
                "event": "assistant",
                "claude_event": claude_event,
            }

        path = _write_trace(
            tmp_path,
            [
                reply("msg_main_1"),
                reply("msg_sub_1", parent="toolu_task"),
                reply("msg_sub_2", parent="toolu_task"),
                reply("msg_main_2"),
            ],
        )
        assert AgentTraceParser(trace_path=path).parse_trace()["steps"] == 2

    def test_claude_result_alone_cannot_determine_steps(self, tmp_path: Path) -> None:
        path = _write_trace(
            tmp_path,
            [
                {
                    "phase": "diagnosis",
                    "event": "assistant",
                    "claude_event": {"message": {"id": "msg_1", "content": []}},
                },
                {
                    "phase": "submission",
                    "event": "result",
                    "claude_event": {"is_error": False, "num_turns": 7},
                },
            ],
        )
        assert AgentTraceParser(trace_path=path).parse_trace()["steps"] == 1
        all_phases = AgentTraceParser(trace_path=path, phase_filter=None)
        assert all_phases.parse_trace()["steps"] is None
        submission = AgentTraceParser(trace_path=path, phase_filter="submission")
        assert submission.parse_trace()["steps"] is None

    def test_empty_proxy_log_takes_precedence_over_trace(self, tmp_path: Path) -> None:
        path = _write_trace(
            tmp_path,
            [
                {
                    "phase": "diagnosis",
                    "event": "result",
                    "claude_event": {
                        "num_turns": 41,
                        "usage": {"input_tokens": 10, "output_tokens": 4},
                    },
                },
            ],
        )
        ModelCallLog(tmp_path / "model_calls.jsonl")
        metrics = AgentTraceParser(trace_path=path).parse_trace()
        assert (metrics["steps"], metrics["in_tokens"], metrics["out_tokens"]) == (
            0,
            0,
            0,
        )

    def test_llm_end_still_counts_each_completion(self, tmp_path: Path) -> None:
        path = _write_trace(
            tmp_path,
            [
                {
                    "phase": "diagnosis",
                    "event": "llm_end",
                    "usage_metadata": {"input_tokens": 11, "output_tokens": 3},
                },
                {
                    "phase": "diagnosis",
                    "event": "llm_end",
                    "usage_metadata": {"input_tokens": 9, "output_tokens": 2},
                },
                {"phase": "diagnosis", "event": "tool_start"},
            ],
        )
        metrics = AgentTraceParser(trace_path=path).parse_trace()
        assert metrics["steps"] == 2
        assert metrics["in_tokens"] == 20
        assert metrics["out_tokens"] == 5
        assert metrics["tool_calls"] == 1

    def test_codex_turn_completed_counts_each_turn(self, tmp_path: Path) -> None:
        path = _write_trace(
            tmp_path,
            [
                {
                    "phase": "diagnosis",
                    "event": "turn.completed",
                    "codex_event": {"usage": {"input_tokens": 8, "output_tokens": 1}},
                },
                {
                    "phase": "diagnosis",
                    "event": "turn.completed",
                    "codex_event": {"usage": {"input_tokens": 4, "output_tokens": 2}},
                },
            ],
        )
        metrics = AgentTraceParser(trace_path=path).parse_trace()
        assert metrics["steps"] == 2
        assert metrics["in_tokens"] == 12
        assert metrics["out_tokens"] == 3

    def test_langchain_cache_details_are_not_double_counted(
        self, tmp_path: Path
    ) -> None:
        path = _write_trace(
            tmp_path,
            [
                {
                    "phase": "diagnosis",
                    "event": "llm_end",
                    "usage_metadata": {
                        "input_tokens": 100,
                        "output_tokens": 8,
                        "input_token_details": {"cache_read": 80},
                    },
                }
            ],
        )
        metrics = AgentTraceParser(trace_path=path).parse_trace()
        assert metrics["in_tokens"] == 100
        assert metrics["out_tokens"] == 8

    def test_openai_prompt_token_aliases(self, tmp_path: Path) -> None:
        path = _write_trace(
            tmp_path,
            [
                {
                    "phase": "diagnosis",
                    "event": "llm_end",
                    "usage_metadata": {
                        "prompt_tokens": 40,
                        "completion_tokens": 6,
                    },
                }
            ],
        )
        metrics = AgentTraceParser(trace_path=path).parse_trace()
        assert metrics["in_tokens"] == 40
        assert metrics["out_tokens"] == 6

    def test_reasoning_tokens_summed_as_subset(self, tmp_path: Path) -> None:
        path = _write_trace(
            tmp_path,
            [
                {
                    "phase": "diagnosis",
                    "event": "llm_end",
                    "usage_metadata": {
                        "input_tokens": 10,
                        "output_tokens": 100,
                        "reasoning_tokens": 70,
                    },
                },
                {
                    "phase": "diagnosis",
                    "event": "llm_end",
                    "usage_metadata": {
                        "prompt_tokens": 5,
                        "completion_tokens": 50,
                        "completion_tokens_details": {"reasoning_tokens": 40},
                    },
                },
            ],
        )
        metrics = AgentTraceParser(trace_path=path).parse_trace()
        assert metrics["in_tokens"] == 15
        assert metrics["out_tokens"] == 150
        assert metrics["reasoning_tokens"] == 110

    def test_time_taken_ignores_lab_host_clock(self, tmp_path: Path) -> None:
        # A lab restored from a snapshot runs behind the agent host's clock.
        path = _write_trace(
            tmp_path,
            [
                {
                    "timestamp": "2026-10-13T12:00:00+00:00",
                    "phase": "diagnosis",
                    "event": "agent_start",
                },
                {
                    "timestamp": "2026-10-13T11:50:00+00:00",
                    "phase": "diagnosis",
                    "event": "diagnosis_frozen",
                    "origin": "remote",
                },
                {
                    "timestamp": "2026-10-13T12:02:00+00:00",
                    "phase": "diagnosis",
                    "event": "agent_done",
                },
            ],
        )
        metrics = AgentTraceParser(trace_path=path).parse_trace()
        assert metrics["time_taken"] == 120

    def test_empty_tool_calls_log_reports_zero_calls(self, tmp_path: Path) -> None:
        trace = _write_trace(tmp_path, [{"phase": "diagnosis", "event": "tool_start"}])
        (tmp_path / "tool_calls.jsonl").write_text("", encoding="utf-8")
        metrics = AgentTraceParser(trace_path=trace).parse_trace()
        assert metrics["tool_calls"] == 0
        assert metrics["tool_errors"] == 0

    def test_unreadable_tool_calls_log_raises_instead_of_reporting_zero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        trace = _write_trace(tmp_path, [{"phase": "diagnosis", "event": "tool_start"}])
        tool_log = tmp_path / "tool_calls.jsonl"
        tool_log.write_text('{"phase":"diagnosis"}\n', encoding="utf-8")
        real_open = Path.open

        def _deny_tool_log(self: Path, *args, **kwargs):
            if self == tool_log:
                raise PermissionError(f"cannot read {self}")
            return real_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", _deny_tool_log)
        parser = AgentTraceParser(trace_path=trace)
        with pytest.raises(PermissionError, match="tool_calls.jsonl"):
            parser.parse_trace()
        # Unreadable host log must not silently clobber counters to 0.
        assert parser.tool_calls == 1

    @pytest.mark.parametrize(
        ("content", "match"),
        [
            ('{"phase":"diagnosis"}\n{broken\n', r"tool_calls\.jsonl:2"),
            ('{"phase":"diagnosis"}\n["not-an-object"]\n', r"tool_calls\.jsonl:2"),
        ],
    )
    def test_malformed_or_non_dict_tool_calls_raise_with_location(
        self, tmp_path: Path, content: str, match: str
    ) -> None:
        trace = _write_trace(tmp_path, [])
        (tmp_path / "tool_calls.jsonl").write_text(content, encoding="utf-8")
        with pytest.raises(ValueError, match=match):
            AgentTraceParser(trace_path=trace).parse_trace()

    def test_unreadable_and_malformed_messages_log_raise_without_host_logs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        trace_file = tmp_path / "messages.jsonl"
        trace_file.write_text('{"phase":"diagnosis"}\n[1, 2]\n', encoding="utf-8")
        with pytest.raises(ValueError, match=r"messages\.jsonl:2"):
            AgentTraceParser(trace_path=str(trace_file)).parse_trace()

        trace_file.write_text('{"phase":"diagnosis"}\n{bad\n', encoding="utf-8")
        with pytest.raises(ValueError, match=r"messages\.jsonl:2"):
            AgentTraceParser(trace_path=str(trace_file)).parse_trace()

        real_open = Path.open

        def _deny_messages(self: Path, *args, **kwargs):
            if self == trace_file:
                raise PermissionError(f"cannot read {self}")
            return real_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", _deny_messages)
        with pytest.raises(PermissionError, match="messages.jsonl"):
            AgentTraceParser(trace_path=str(trace_file)).parse_trace()
