"""Run-validity gates on synthetic trial directories (formats from real runs)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nika.evaluator.validity import (
    DEFAULT_MAX_HARNESS_RATE,
    detect_trial_validity,
    validity_findings,
)

pytestmark = pytest.mark.unit

LONG_REPORT = "# Report\n\n" + "The OSPF adjacency on r1 is down. " * 20


def _jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _llm_end(phase: str, *, reason: str, text: str = "", out: int = 10) -> dict:
    return {
        "phase": phase,
        "event": "llm_end",
        "text": text,
        "generation_info": str({"finish_reason": reason, "model_name": "m"}),
        "usage_metadata": str({"input_tokens": 5, "output_tokens": out}),
    }


def _trial(
    root: Path,
    *,
    submission: bool = True,
    report: str = LONG_REPORT,
    turns: list[dict] | None = None,
    extra_events: list[dict] | None = None,
    recheck: list[str] | None = None,
    ground_truth: bool = True,
) -> Path:
    root.mkdir(parents=True)
    (root / "run.json").write_text(
        json.dumps({"status": "finished", "max_tokens": 100})
    )
    if ground_truth:
        (root / "ground_truth.json").write_text("{}")
    if submission:
        (root / "submission.json").write_text(json.dumps({"root_causes": []}))
    rows = list(turns or [_llm_end("diagnosis", reason="stop", text=report)])
    rows += extra_events or []
    rows.append({"phase": "diagnosis", "event": "diagnosis_frozen", "report": report})
    _jsonl(root / "messages.jsonl", rows)
    _jsonl(
        root / "nika.jsonl",
        [
            {
                "event": "fault_presence_recheck",
                "data": {"phase": "before_cleanup", "fault": f, "result": "absent"},
            }
            for f in recheck or []
        ],
    )
    return root


def test_clean_trial_has_no_flags(tmp_path: Path) -> None:
    assert detect_trial_validity(_trial(tmp_path / "t")).flags == []


def test_interrupted_claude_assistant_is_still_a_real_trajectory(
    tmp_path: Path,
) -> None:
    trial = _trial(tmp_path / "t")
    _jsonl(
        trial / "messages.jsonl",
        [
            {
                "event": "assistant",
                "claude_event": {
                    "message": {
                        "content": [{"type": "text", "text": "Checking routes"}]
                    }
                },
            }
        ],
    )
    assert "empty_trace" not in detect_trial_validity(trial).flags


@pytest.mark.parametrize(
    "content",
    [None, "", "{}\n", '{"event":"phase_start"}\n', '{"event":[]}\n', "invalid\n"],
)
def test_empty_agent_trajectory_is_always_rejected(
    tmp_path: Path, content: str | None
) -> None:
    trial = _trial(tmp_path / "t")
    messages = trial / "messages.jsonl"
    if content is None:
        messages.unlink()
    else:
        messages.write_text(content)
    result = detect_trial_validity(trial)
    assert "empty_trace" in result.flags
    assert "empty_report" in result.flags
    errors, _ = validity_findings({"empty_trace": 1}, 1000)
    assert errors


def test_no_submission_and_infra(tmp_path: Path) -> None:
    flags = detect_trial_validity(
        _trial(tmp_path / "t", submission=False, ground_truth=False)
    ).flags
    assert flags == ["no_submission", "infra_error"]


def test_truncated_submission_turn_and_token_cap(tmp_path: Path) -> None:
    turns = [
        _llm_end("diagnosis", reason="stop", text=LONG_REPORT),
        _llm_end("submission", reason="length", out=100),
    ]
    result = detect_trial_validity(_trial(tmp_path / "a", turns=turns))
    assert result.flags == ["truncated_final_turn"]
    assert result.details["truncated_phases"] == ["submission"]

    capped = [_llm_end("diagnosis", reason="stop", out=100)]
    assert (
        "truncated_final_turn"
        in detect_trial_validity(_trial(tmp_path / "b", turns=capped)).flags
    )


def test_max_steps_with_pre_tool_narration_is_empty_report(tmp_path: Path) -> None:
    narration = "Let me check connectivity first."
    turns = [_llm_end("diagnosis", reason="tool_calls", text=narration)]
    events = [{"phase": "diagnosis", "event": "max_steps_reached", "max_steps": 100}]
    result = detect_trial_validity(
        _trial(tmp_path / "t", report=narration, turns=turns, extra_events=events)
    )
    assert result.flags == ["empty_report", "max_steps_exhausted"]
    assert result.details["max_steps_wrapup_report"] is False


def test_max_steps_with_wrapup_report(tmp_path: Path) -> None:
    events = [{"phase": "diagnosis", "event": "max_steps_reached", "max_steps": 100}]
    result = detect_trial_validity(_trial(tmp_path / "t", extra_events=events))
    assert result.flags == ["max_steps_exhausted"]
    assert result.details["max_steps_wrapup_report"] is True


def test_fault_absent_at_cleanup(tmp_path: Path) -> None:
    result = detect_trial_validity(_trial(tmp_path / "t", recheck=["dhcp_down"]))
    assert result.flags == ["fault_absent_at_cleanup"]
    errors, warnings = validity_findings(
        {"fault_absent_at_cleanup": 1}, 1000, max_harness_rate=1.0
    )
    assert not errors
    assert len(warnings) == 1 and "fault_absent_at_cleanup" in warnings[0]


def test_fault_presence_unverified_without_cleanup_record(tmp_path: Path) -> None:
    trial = _trial(tmp_path / "t")
    (trial / "ground_truth.json").write_text(json.dumps({"is_anomaly": True}))
    result = detect_trial_validity(trial)
    assert result.flags == []
    assert result.details["fault_presence"] == "unverified"

    healthy = _trial(tmp_path / "healthy")
    assert "fault_presence" not in detect_trial_validity(healthy).details


def test_findings_fail_only_on_harness_flags_over_threshold() -> None:
    counts = {"truncated_final_turn": 6, "max_steps_exhausted": 50}
    errors, warnings = validity_findings(counts, 100)
    assert len(errors) == 1 and "truncated_final_turn" in errors[0]
    assert len(warnings) == 1 and "max_steps_exhausted" in warnings[0]

    errors, warnings = validity_findings({"infra_error": 5}, 100)
    assert not errors and warnings  # at the 5% limit, not above it
    assert DEFAULT_MAX_HARNESS_RATE == 0.05


@pytest.mark.parametrize(
    ("claude_event", "expect_truncated"),
    [
        ({"stop_reason": "max_tokens"}, True),
        ("{'stop_reason': 'max_tokens'}", True),
        ('{"stop_reason": "length", "is_error": false}', True),
        ("{not valid python or json", False),
        ("[1, 2, 3]", False),
    ],
)
def test_claude_result_stop_reason_handles_dict_repr_and_malformed(
    tmp_path: Path, claude_event: object, expect_truncated: bool
) -> None:
    trial = _trial(
        tmp_path / "t",
        turns=[{"phase": "diagnosis", "event": "result", "claude_event": claude_event}],
    )
    result = detect_trial_validity(trial)
    assert ("truncated_final_turn" in result.flags) is expect_truncated
    if expect_truncated:
        assert result.details["truncated_phases"] == ["diagnosis"]
    else:
        assert "truncated_phases" not in result.details


@pytest.mark.parametrize(
    ("claude_event", "expect_activity"),
    [
        (
            {"message": "{'content': [{'type': 'text', 'text': 'Checking routes'}]}"},
            True,
        ),
        (
            "{'message': {'content': [{'type': 'text', 'text': 'Checking routes'}]}}",
            True,
        ),
        ({"message": {"content": "Checking routes"}}, True),
        ("{'message': {'content': 'Checking routes'}}", True),
        ({"message": {"content": "   "}}, False),
        ({"message": {"content": []}}, False),
        ("{malformed", False),
    ],
)
def test_claude_assistant_activity_handles_repr_string_content_and_malformed(
    tmp_path: Path, claude_event: object, expect_activity: bool
) -> None:
    trial = _trial(tmp_path / "t")
    _jsonl(
        trial / "messages.jsonl",
        [{"event": "assistant", "claude_event": claude_event}],
    )
    flags = detect_trial_validity(trial).flags
    assert ("empty_trace" not in flags) is expect_activity


def test_validity_preserves_unicode_line_separators_inside_json_strings(
    tmp_path: Path,
) -> None:
    trial = _trial(tmp_path / "t")
    report_with_separators = f"{LONG_REPORT}\u2028line two\u2029line three"
    rows = [
        _llm_end("diagnosis", reason="stop", text=report_with_separators),
        {
            "phase": "diagnosis",
            "event": "diagnosis_frozen",
            "report": report_with_separators,
        },
    ]
    (trial / "messages.jsonl").write_bytes(
        b"".join(
            (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8") for row in rows
        )
    )
    assert detect_trial_validity(trial).flags == []
