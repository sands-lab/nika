"""Unstructured submission: answer parsing, majority vote, traces, and mode settings."""

from __future__ import annotations

import asyncio
import json
from io import BytesIO, TextIOWrapper
from unittest.mock import AsyncMock

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from pydantic import ValidationError

from nika.evaluator.report_mapper import (
    MapperModel,
    ReportMapper,
    agree,
    parse_answer,
    vote,
)
from nika.run_config.schema import AgentSubmissionSettings

pytestmark = pytest.mark.unit

_HEALTHY = {"is_anomaly": False, "root_causes": []}
_CATALOG = {"catalog_ids": {"link/a--b", "node/pc1"}, "fault_types": {"link_down"}}
_LINK_DOWN = {
    "is_anomaly": True,
    "root_causes": [{"resource_id": "link/a--b", "fault_type": "link_down"}],
}


def test_parse_last_answer_and_deduplicate_causes():
    healthy, fault = json.dumps(_HEALTHY), json.dumps(_LINK_DOWN)
    repeated = json.dumps({**_LINK_DOWN, "root_causes": _LINK_DOWN["root_causes"] * 2})
    assert parse_answer(healthy, **_CATALOG) == (_HEALTHY, "")
    assert parse_answer(f"Answer:\n```json\n{repeated}\n```", **_CATALOG) == (
        _LINK_DOWN,
        "",
    )
    text = (
        f"Earlier: {healthy} Final: {fault}" + ' followed by {"id":"node/pc1"} done {x}'
    )
    assert parse_answer(text, **_CATALOG) == (_LINK_DOWN, "")


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("no fault found", "no JSON object"),
        ('{"is_anomaly":"yes","root_causes":[]}', "boolean"),
        ('{"is_anomaly":true,"root_causes":[]}', "non-empty"),
        ('{"is_anomaly":false,"root_causes":[{}]}', "non-empty"),
        (
            json.dumps(_LINK_DOWN).replace("link/a--b", "node/pc9"),
            "not in the supplied canonical resource inventory",
        ),
    ],
)
def test_parse_answer_rejects_invalid(text: str, error: str) -> None:
    answer, message = parse_answer(text, **_CATALOG)
    assert answer is None and error in message


_SINGLE = {"mode": "unstructured", "provider": "custom", "model": "m"}
_MAPPERS = [
    {"provider": "anthropic", "model": "a", "weight": 10},
    {"provider": "custom", "model": "q", "samples": 3, "temperature": 0.7},
]
_MULTI = {"mode": "unstructured", "mappers": _MAPPERS}


def test_submission_settings_mappers():
    assert AgentSubmissionSettings().mode == "structured"
    single = AgentSubmissionSettings(**_SINGLE, samples=3)
    assert single.identity() == {**_SINGLE, "samples": 3}
    assert [m.model for m in single.mapper_settings()] == ["m"]
    several = AgentSubmissionSettings(**_MULTI, min_agreement=2)
    assert several.identity()["min_agreement"] == 2
    assert [m.weight for m in several.mapper_settings()] == [10, 1]


@pytest.mark.parametrize(
    ("settings", "error"),
    [
        ({"model": "m"}, "only to mode: unstructured"),
        ({"mode": "unstructured", "provider": "custom"}, "requires provider and model"),
        ({**_SINGLE, "samples": 0}, "samples must be >= 1"),
        ({"temperature": 0.7}, "apply only"),
        ({**_SINGLE, **_MULTI}, "not both"),
        ({**_MULTI, "min_agreement": 3}, "between 1 and the number"),
        ({"min_agreement": 2}, "only to mode: unstructured"),
        ({**_SINGLE, "temperature": float("inf")}, "finite number"),
        (
            {
                "mode": "unstructured",
                "mappers": [{**_MAPPERS[0], "weight": float("nan")}],
            },
            "finite number",
        ),
    ],
)
def test_submission_settings_reject_invalid_combinations(settings, error):
    with pytest.raises(ValidationError, match=error):
        AgentSubmissionSettings(**settings)


def _model(name, *replies, samples=1, weight=1):
    responses = [r if isinstance(r, str) else json.dumps(r) for r in replies]
    llm = FakeListChatModel(responses=responses)
    return MapperModel(llm, "custom", name, samples=samples, weight=weight)


@pytest.fixture
def submit_report(tmp_path, monkeypatch):
    context = {
        "resources": [{"id": "link/a--b"}, {"id": "link/b--c"}],
        "fault_ontology": [{"id": "link_down"}],
    }
    run = dict(session_id="s", scenario_name="x", trace_dir=str(tmp_path))

    def submit(*models, min_agreement=1, rejection=None):
        record = AsyncMock(return_value=rejection or "Submitted")
        monkeypatch.setattr("nika.evaluator.report_mapper._record", record)
        mapper = ReportMapper(list(models), min_agreement=min_agreement)
        result = asyncio.run(
            mapper.run("report", context, stream_output=bool(rejection), **run)
        )
        if rejection:
            assert result == rejection
        rows = (tmp_path / "messages.jsonl").read_text().splitlines()
        return list(map(json.loads, rows)), [c.args[0] for c in record.await_args_list]

    return submit


def test_report_mapper_traces_samples_and_vote(submit_report) -> None:
    rows, recorded = submit_report(
        _model("m", "no idea", _LINK_DOWN, _HEALTHY, _LINK_DOWN, samples=3)
    )
    samples = [r for r in rows if r["event"] == "submission_sample"]
    assert [(r["sample"], r["attempt"], r["answer"] is None) for r in samples] == [
        (1, 1, True),
        (1, 2, False),
        (2, 1, False),
        (3, 1, False),
    ]
    assert samples[0]["text"] == "no idea" and "no JSON object" in samples[0]["error"]
    (vote,) = [r for r in rows if r["event"] == "submission_vote"]
    assert vote["chosen"] == _LINK_DOWN and recorded == [_LINK_DOWN]
    assert vote["votes"] == [
        {"answer": _LINK_DOWN, "count": 2},
        {"answer": _HEALTHY, "count": 1},
    ]
    assert vote["answers"][1] == _HEALTHY


def test_bad_mapper_cannot_cancel_the_other_two_votes(submit_report):
    # A decoding failure gets one correction. A provider outage abstains.
    deep = '{"root_causes":' + "[" * 10000
    broken = MapperModel(AsyncMock(), provider="custom", model="a", samples=2)
    block = []
    for _ in range(10000):
        block = [block]
    # Malformed Unicode in either response must still produce readable JSONL.
    broken.llm.ainvoke.side_effect = [
        deep + "\ud800",
        TimeoutError("offline\ud800"),
        [{"type": "text", "text": block}],
        TimeoutError("offline"),
    ]
    rows, recorded = submit_report(
        broken, _model("b", _LINK_DOWN), _model("c", _LINK_DOWN), min_agreement=2
    )
    samples = [r for r in rows if r["event"] == "submission_sample"]
    assert [r["mapper"] for r in samples] == [1, 1, 1, 1, 2, 3]
    assert [r["attempt"] for r in samples] == [1, 2, 1, 2, 1, 1]
    assert samples[0]["text"] == deep + "\ud800"
    assert "nesting" in samples[0]["error"] and "TimeoutError" in samples[1]["error"]
    assert "RecursionError" in samples[2]["error"]
    assert recorded == [_LINK_DOWN]


def test_mapper_rejection_with_strict_stderr(submit_report, monkeypatch):
    stream = TextIOWrapper(BytesIO(), encoding="utf-8", errors="strict")
    monkeypatch.setattr("sys.stderr", stream)
    rejection = "ERROR: bad reply\ud800"
    rows, recorded = submit_report(_model("a", _LINK_DOWN), rejection=rejection)
    assert recorded == [_LINK_DOWN]
    assert rows[-1]["event"] == "agent_error" and rows[-1]["error"] == rejection


def test_mapper_model_client_targets_custom_endpoint(monkeypatch) -> None:
    monkeypatch.setenv("NIKA_CUSTOM_BASE_URL", "http://vllm:8000/v1")
    monkeypatch.delenv("NIKA_CUSTOM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    settings = AgentSubmissionSettings(
        mode="unstructured", provider="custom", model="qwen"
    )
    (mapper,) = ReportMapper.from_settings(settings, max_tokens=512).models
    llm = mapper.llm
    assert llm.model_name == "qwen"
    assert llm.openai_api_base == "http://vllm:8000/v1"
    # max_tokens stays max_tokens: not every OpenAI-compatible server accepts
    # max_completion_tokens.
    assert llm.extra_body == {"max_tokens": 512} and llm.max_tokens is None
    assert llm.streaming and llm.stream_usage


@pytest.mark.parametrize(
    ("answers", "weights", "min_agreement", "chosen"),
    [
        # Most models win, whatever the weights.
        ([_HEALTHY, _LINK_DOWN, _LINK_DOWN], [10, 1, 1], 1, _LINK_DOWN),
        # Ties go to the highest-weight supporter, then to configuration order.
        ([_HEALTHY, _LINK_DOWN], [1, 10], 1, _LINK_DOWN),
        ([_HEALTHY, _LINK_DOWN], [1, 1], 1, _HEALTHY),
        # A 2-2 split meets min_agreement 2; the weight breaks the tie.
        ([_HEALTHY, _HEALTHY, _LINK_DOWN, _LINK_DOWN], [1, 1, 5, 1], 2, _LINK_DOWN),
        # Disagreeing models, or an abstaining one, miss min_agreement 2.
        ([_HEALTHY, _LINK_DOWN], [1, 1], 2, None),
        ([_LINK_DOWN, None], [1, 1], 2, None),
        ([None, None], [1, 1], 1, None),
    ],
)
def test_agree_votes_across_models(answers, weights, min_agreement, chosen) -> None:
    assert agree(answers, weights, min_agreement=min_agreement)[0] == chosen


def test_vote_prefers_count_then_earliest():
    answers = [_HEALTHY, _LINK_DOWN]
    assert vote(answers)[0]["answer"] == _HEALTHY
    assert vote([*answers, _LINK_DOWN])[0] == {"answer": _LINK_DOWN, "count": 2}


@pytest.mark.parametrize(("min_agreement", "chosen"), [(1, _LINK_DOWN), (2, None)])
def test_report_mapper_votes_across_models(
    submit_report, min_agreement, chosen
) -> None:
    second = {"resource_id": "link/b--c", "fault_type": "link_down"}
    both_links = {**_LINK_DOWN, "root_causes": [*_LINK_DOWN["root_causes"], second]}
    rows, recorded = submit_report(
        _model("a", _HEALTHY),
        # Three samples still contribute only one vote.
        _model("b", _LINK_DOWN, _HEALTHY, _LINK_DOWN, samples=3, weight=5),
        _model("c", both_links),
        min_agreement=min_agreement,
    )
    prompts = [r["text"] for r in rows if r["event"] == "prompt"]
    assert len(prompts) == 5 and len(set(prompts)) == 1
    votes = [r for r in rows if r["event"] == "submission_vote"]
    assert [(v["model"], v["chosen"]) for v in votes] == [
        ("a", _HEALTHY),
        ("b", _LINK_DOWN),
        ("c", both_links),
    ]
    (agreement,) = [r for r in rows if r["event"] == "submission_agreement"]
    assert agreement["min_agreement"] == min_agreement
    assert [(v["count"], v["models"]) for v in agreement["votes"]] == [
        (1, [2]),
        (1, [1]),
        (1, [3]),
    ]
    assert agreement["chosen"] == chosen
    assert recorded == ([] if chosen is None else [chosen])


@pytest.mark.parametrize("fields", [{}, {"root_causes": None}, {"root_causes": {}}])
def test_optional_healthy_causes(fields):
    assert parse_answer(json.dumps({"is_anomaly": False, **fields}), **_CATALOG) == (
        _HEALTHY,
        "",
    )


def test_record_logs_tool_error_on_mcp_tool_exception(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace

    from langchain_core.tools import ToolException

    from nika.evaluation import report_mapper
    from nika.evaluation.report_mapper import _record

    class _FakeLogger:
        def __init__(self) -> None:
            self.events: list[tuple[str, dict]] = []

        def log(self, event: str, payload: dict) -> None:
            self.events.append((event, payload))

    captured: dict = {}

    class _FakeClient:
        def __init__(self, connections, *, handle_tool_errors=True) -> None:
            captured["handle_tool_errors"] = handle_tool_errors

        async def get_tools(self):
            return [
                SimpleNamespace(
                    name="submit",
                    ainvoke=AsyncMock(side_effect=ToolException("MCP submit failed")),
                )
            ]

    monkeypatch.setattr(
        "nika.agents.mcp_config.load_session_mcp_config",
        lambda *a, **kw: {"task_mcp_server": {}},
    )
    monkeypatch.setattr(
        "langchain_mcp_adapters.client.MultiServerMCPClient", _FakeClient
    )

    logger = _FakeLogger()
    result = asyncio.run(
        _record(_HEALTHY, session_id="s", scenario_name="x", logger=logger)  # type: ignore[arg-type]
    )
    assert captured["handle_tool_errors"] is False
    assert result.startswith(report_mapper.ERROR_PREFIX)
    assert "MCP submit failed" in result
    assert [event for event, _ in logger.events] == ["tool_start", "tool_error"]
    assert logger.events[1][1]["error"] == "MCP submit failed"
