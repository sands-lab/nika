import json

import pytest

from nika.evaluation.result_log import session_failure_domain, summary_csv_row

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "cached", [{}, {"steps": 41, "in_tokens": 100, "tool_calls": 2}]
)
def test_summary_prefers_host_metrics_without_a_trace(tmp_path, cached) -> None:
    (tmp_path / "eval_metrics.json").write_text(json.dumps(cached))
    call = {
        "phase": "diagnosis",
        "status": 200,
        "llm_request": True,
        "usage": {"input_tokens": 7, "output_tokens": 2},
    }
    (tmp_path / "model_calls.jsonl").write_text(json.dumps(call) + "\n")
    result = summary_csv_row(tmp_path, {})
    assert (result["steps"], result["in_tokens"], result["out_tokens"]) == (1, 7, 2)
    assert result["tool_calls"] == cached.get("tool_calls", 0)


def test_summary_keeps_stored_metrics_when_proxy_log_is_malformed(tmp_path) -> None:
    stored = {"steps": 5, "in_tokens": 100, "out_tokens": 20, "tool_calls": 2}
    (tmp_path / "eval_metrics.json").write_text(json.dumps(stored))
    (tmp_path / "model_calls.jsonl").write_text('{"phase": "diagnosis", \n')
    result = summary_csv_row(tmp_path, {})
    assert (result["steps"], result["in_tokens"], result["out_tokens"]) == (5, 100, 20)
    assert result["tool_calls"] == 2


@pytest.mark.parametrize(("agent_end", "seconds"), [(None, 90), ("01:00", 60)])
def test_time_taken_excludes_teardown_when_recorded(tmp_path, agent_end, seconds):
    run = {"start_time": "2026-01-01T00:00:00", "end_time": "2026-01-01T00:01:30"}
    if agent_end:
        run["agent_end_time"] = f"2026-01-01T00:{agent_end}"
    (tmp_path / "eval_metrics.json").write_text("{}")
    assert summary_csv_row(tmp_path, run)["time_taken"] == seconds


@pytest.mark.parametrize(
    ("run", "domain"),
    [
        ({"failure_domain": "link_interface"}, "link_interface"),
        ({"problem_names": ["link_down"]}, "link_interface"),
        ({"failure_domain": "recorded", "problem_names": ["link_down"]}, "recorded"),
        ({"problem_names": ["link_down", "link_flap"]}, "multiple_faults"),
        ({"problem_names": []}, None),
        ({}, None),
        ({"problem_names": ["no_such_failure"]}, None),
    ],
)
def test_domain_uses_recorded_metadata_then_taxonomy(run, domain) -> None:
    assert session_failure_domain(run) == domain
