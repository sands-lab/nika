"""Published workspace schemas track the Python harness and serialized inputs."""

import json

import pytest
from jsonschema import Draft202012Validator

from agent.runtime.__main__ import main as run_phase
from agent.runtime.task import Task
from sdk.python.export_schemas import SCHEMAS, schemas

pytestmark = pytest.mark.contract


def test_workspace_schemas_match_runtime():
    for path, generated in schemas():
        published = json.loads(path.read_text(encoding="utf-8"))
        assert published == generated, "Run uv run python sdk/python/export_schemas.py"
        Draft202012Validator.check_schema(published)


def test_task_allows_extensions_and_requires_http_servers(agent_task):
    validator = Draft202012Validator(
        json.loads((SCHEMAS / "task.schema.json").read_text())
    )
    task = json.loads((agent_task() / "task.json").read_text())
    task["host_extension"] = 1
    task["max_steps"] = 5.0
    task["llm"] = {"seed": 0.0, "temperature": 1, "top_p": None}
    server = next(iter(task["mcp_servers"].values()))
    server["extension"] = "keep"
    validator.validate(task)
    loaded = Task.from_dict(task)
    assert type(loaded.max_steps) is int and loaded.max_steps == 5
    assert type(loaded.llm.seed) is int and loaded.llm.seed == 0
    assert loaded.llm.sampling() == {"seed": 0, "temperature": 1}
    assert json.loads(loaded.to_json())["mcp_servers"] == task["mcp_servers"]

    for invalid in (
        [],
        task | {"llm": None},
        task | {"llm": {"max_retriess": 1}},
        task | {"llm": {"max_retries": None}},
        task | {"llm": {"stream": 0}},
        task | {"llm": {"temperature": True}},
        task | {"llm": {"seed": 0.5}},
        task | {"model": 1},
        task | {"max_steps": "5"},
        task | {"max_tokens": False},
        task | {"stream_output": "false"},
        task | {"enable_skills": 1},
        task | {"mcp_read_timeout_sec": None},
        task | {"mcp_servers": None},
    ):
        assert not validator.is_valid(invalid)
        with pytest.raises(TypeError):
            Task.from_dict(invalid)
    for entry in (
        {k: v for k, v in server.items() if k != "headers"},
        server | {"headers": {"token": 12}},
        server | {"transport": "stdio"},
        server | {"url": None},
    ):
        invalid = task | {"mcp_servers": {"test": entry}}
        assert not validator.is_valid(invalid)
        with pytest.raises(TypeError, match="MCP server"):
            Task.from_dict(invalid)


@pytest.mark.parametrize(
    ("filename", "invalid"),
    [
        ("report.json", {"report": 12}),
        ("report.json", {"report": " \t\n"}),
        (
            "submission_context.json",
            {"diagnosis_report": "", "fault_ontology": [], "resources": []},
        ),
        ("submission_context.json", {"fault_ontology": [], "resources": []}),
        (
            "submission_context.json",
            {"diagnosis_report": "one", "fault_ontology": [], "resources": None},
        ),
        (
            "submission_context.json",
            {"diagnosis_report": "one", "fault_ontology": [{"id": 1}], "resources": []},
        ),
    ],
)
def test_submission_rejects_invalid_workspace_files(agent_task, filename, invalid):
    workspace = agent_task()
    files = {
        "report.json": {"report": "one"},
        "submission_context.json": {
            "diagnosis_report": "one",
            "fault_ontology": [],
            "resources": [],
        },
    }
    files[filename] = invalid
    for name, payload in files.items():
        (workspace / name).write_text(json.dumps(payload))
    schema = (SCHEMAS / filename).with_suffix(".schema.json")
    assert not Draft202012Validator(json.loads(schema.read_text())).is_valid(invalid)
    with pytest.raises(TypeError, match=filename):
        run_phase("submission")
