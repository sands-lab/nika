from __future__ import annotations

import json
from pathlib import Path

import pytest

from nika.evaluator.trace_parser import AgentTraceParser

pytestmark = pytest.mark.unit


def _write_trace(tmp_path: Path, entries: list[dict]) -> str:
    path = tmp_path / "messages.jsonl"
    path.write_text(
        "".join(json.dumps(entry) + "\n" for entry in entries),
        encoding="utf-8",
    )
    return str(path)


def _claude_event(phase: str, event: str, **fields: object) -> dict:
    return {
        "phase": phase,
        "event": event,
        "claude_event": {"type": event, **fields},
    }


class TraceParserTest:
    @pytest.mark.parametrize(
        "output",
        [
            "[TIMEOUT] Command 'show route' on 'r1' exceeded 10s.",
            "partial output\nNIKA_DEVICE_READ_TIMEOUT",
            [
                {"type": "text", "text": "partial output"},
                {"type": "text", "text": "NIKA_DEVICE_READ_TIMEOUT"},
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
                    "output": "Help text mentions NIKA_DEVICE_READ_TIMEOUT.",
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
                "output": "NIKA_DEVICE_READ_TIMEOUT",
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

    @pytest.mark.parametrize("split_blocks", [False, True], ids=["grouped", "split"])
    def test_claude_parallel_tool_calls_count_as_one_reply(
        self, tmp_path: Path, split_blocks: bool
    ) -> None:
        blocks = [
            {"type": "text", "text": "I'll check both."},
            {"type": "tool_use", "id": "toolu_1", "name": "ping_pair"},
            {"type": "tool_use", "id": "toolu_2", "name": "frr_show_ip_route"},
        ]
        chunks = [[block] for block in blocks] if split_blocks else [blocks]
        path = _write_trace(
            tmp_path,
            [
                *[
                    _claude_event(
                        "diagnosis",
                        "assistant",
                        message={"id": "msg_1", "content": chunk},
                    )
                    for chunk in chunks
                ],
                *[
                    _claude_event(
                        "diagnosis",
                        "user",
                        message={
                            "role": "user",
                            "content": [
                                {"type": "tool_result", "tool_use_id": tool_id}
                            ],
                        },
                    )
                    for tool_id in ("toolu_1", "toolu_2")
                ],
                _claude_event("diagnosis", "assistant", message={"id": "msg_2"}),
                _claude_event(
                    "diagnosis",
                    "result",
                    subtype="success",
                    is_error=False,
                    num_turns=3,
                    usage={
                        "input_tokens": 16262,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 107648,
                        "output_tokens": 11272,
                    },
                ),
            ],
        )
        metrics = AgentTraceParser(trace_path=path).parse_trace()
        assert metrics["steps"] == 2
        assert metrics["in_tokens"] == 16262 + 107648
        assert metrics["out_tokens"] == 11272
        assert metrics["tool_calls"] == 2

    def test_claude_assistant_events_without_ids_count_individually(
        self, tmp_path: Path
    ) -> None:
        path = _write_trace(
            tmp_path,
            [
                _claude_event("diagnosis", "assistant", message={"content": []}),
                _claude_event("diagnosis", "assistant", message={"id": None}),
                _claude_event("diagnosis", "result", num_turns=4),
            ],
        )
        assert AgentTraceParser(trace_path=path).parse_trace()["steps"] == 2

    def test_claude_result_without_num_turns_counts_one_step(
        self, tmp_path: Path
    ) -> None:
        path = _write_trace(
            tmp_path,
            [
                _claude_event(
                    "diagnosis",
                    "result",
                    usage={"input_tokens": 10, "output_tokens": 4},
                ),
                _claude_event(
                    "diagnosis",
                    "result",
                    is_error=True,
                    subtype="error_during_execution",
                    num_turns=2,
                    usage={"input_tokens": 20, "output_tokens": 5},
                ),
            ],
        )
        metrics = AgentTraceParser(trace_path=path).parse_trace()
        assert metrics["steps"] == 1
        assert metrics["in_tokens"] == 10
        assert metrics["out_tokens"] == 4

    def test_claude_max_turns_result_keeps_reply_count_and_usage(
        self, tmp_path: Path
    ) -> None:
        max_steps = 3
        path = _write_trace(
            tmp_path,
            [
                *[
                    _claude_event("diagnosis", "assistant", message={"id": f"msg_{i}"})
                    for i in range(max_steps)
                ],
                _claude_event(
                    "diagnosis",
                    "result",
                    is_error=True,
                    subtype="error_max_turns",
                    num_turns=max_steps + 1,
                    usage={"input_tokens": 30, "output_tokens": 6},
                ),
            ],
        )
        metrics = AgentTraceParser(trace_path=path).parse_trace()
        assert metrics["steps"] == max_steps
        assert metrics["in_tokens"] == 30
        assert metrics["out_tokens"] == 6

    @pytest.mark.parametrize("submission_has_assistant", [True, False])
    def test_claude_steps_are_scoped_by_phase(
        self, tmp_path: Path, submission_has_assistant: bool
    ) -> None:
        entries = [
            _claude_event("diagnosis", "assistant", message={"id": "msg_1"}),
            _claude_event("diagnosis", "assistant", message={"id": "msg_2"}),
            _claude_event("diagnosis", "result", num_turns=4),
        ]
        if submission_has_assistant:
            entries.append(
                _claude_event("submission", "assistant", message={"id": "msg_1"})
            )
        entries.append(_claude_event("submission", "result", num_turns=3))
        path = _write_trace(tmp_path, entries)

        submission_steps = 1 if submission_has_assistant else 3
        assert AgentTraceParser(trace_path=path).parse_trace()["steps"] == 2
        assert (
            AgentTraceParser(path, phase_filter="submission").parse_trace()["steps"]
            == submission_steps
        )
        assert (
            AgentTraceParser(path, phase_filter=None).parse_trace()["steps"]
            == 2 + submission_steps
        )

    def test_claude_host_model_calls_override_trace_metrics(
        self, tmp_path: Path
    ) -> None:
        path = _write_trace(
            tmp_path,
            [
                _claude_event("diagnosis", "assistant", message={"id": "msg_1"}),
                _claude_event(
                    "diagnosis",
                    "result",
                    num_turns=3,
                    usage={"input_tokens": 30, "output_tokens": 6},
                ),
            ],
        )
        host_call = {
            "phase": "diagnosis",
            "llm_request": True,
            "status": 200,
            "usage": {"input_tokens": 7, "output_tokens": 2},
        }
        (tmp_path / "model_calls.jsonl").write_text(
            (json.dumps(host_call) + "\n") * 2, encoding="utf-8"
        )

        metrics = AgentTraceParser(trace_path=path).parse_trace()
        assert (metrics["steps"], metrics["in_tokens"], metrics["out_tokens"]) == (
            2,
            14,
            4,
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
