import json

import pytest
from nika.evaluator.result_log import (
    build_eval_result_from_session_dir,
    resolve_failure_metadata,
)
from nika.problems.registry import get_problem_class

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "cached", [{}, {"steps": 41, "in_tokens": 100, "tool_calls": 2}]
)
def test_summary_prefers_host_metrics_without_a_trace(tmp_path, cached) -> None:
    (tmp_path / "run.json").write_text('{"status":"finished"}')
    (tmp_path / "ground_truth.json").write_text("{}")
    (tmp_path / "eval_metrics.json").write_text(json.dumps(cached))
    call = {
        "phase": "diagnosis",
        "status": 200,
        "llm_request": True,
        "usage": {"input_tokens": 7, "output_tokens": 2},
    }
    (tmp_path / "model_calls.jsonl").write_text(json.dumps(call) + "\n")
    result = build_eval_result_from_session_dir(tmp_path)
    assert (result.steps, result.in_tokens, result.out_tokens) == (1, 7, 2)
    assert result.tool_calls == cached.get("tool_calls", 0)


def test_summary_keeps_stored_metrics_when_proxy_log_is_malformed(tmp_path) -> None:
    (tmp_path / "run.json").write_text('{"status":"finished"}')
    (tmp_path / "ground_truth.json").write_text("{}")
    stored = {"steps": 5, "in_tokens": 100, "out_tokens": 20, "tool_calls": 2}
    (tmp_path / "eval_metrics.json").write_text(json.dumps(stored))
    (tmp_path / "model_calls.jsonl").write_text('{"phase": "diagnosis", \n')
    result = build_eval_result_from_session_dir(tmp_path)
    assert (result.steps, result.in_tokens, result.out_tokens) == (5, 100, 20)
    assert result.tool_calls == 2


def test_failure_metadata_uses_one_domain_field() -> None:
    assert resolve_failure_metadata({"failure_domain": "link_interface"}) == {
        "failure_domain": "link_interface",
    }


def test_failure_metadata_merges_taxonomy_domain_from_problem() -> None:
    problem = get_problem_class("link_down")
    assert problem is not None
    resolved = resolve_failure_metadata({"problem_names": ["link_down"]})
    assert resolved["failure_domain"] == problem.taxonomy_metadata()["failure_domain"]


def test_failure_metadata_explicit_domain_wins_over_taxonomy() -> None:
    resolved = resolve_failure_metadata(
        {"failure_domain": "link_interface", "problem_names": ["link_down"]}
    )
    assert resolved["failure_domain"] == "link_interface"


def test_failure_metadata_missing_or_unknown_problem_yields_none() -> None:
    assert resolve_failure_metadata({"problem_names": []}) == {"failure_domain": None}
    assert resolve_failure_metadata({}) == {"failure_domain": None}
    assert resolve_failure_metadata({"problem_names": ["no_such_problem"]}) == {
        "failure_domain": None,
    }
