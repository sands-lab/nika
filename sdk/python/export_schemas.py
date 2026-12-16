"""Export JSON Schema for the files exchanged between a host and a harness."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import TypeAdapter

from agent.runtime.contract import (
    REPORT_FILENAME,
    SUBMISSION_CONTEXT_FILENAME,
    TASK_FILENAME,
    DiagnosisReport,
    SubmissionContext,
)
from agent.runtime.task import LlmClientSettings, Task

SCHEMAS = Path(__file__).parent / "schemas"
FILES = {
    TASK_FILENAME: Task,
    REPORT_FILENAME: DiagnosisReport,
    SUBMISSION_CONTEXT_FILENAME: SubmissionContext,
}


def schemas():
    for name, model in FILES.items():
        schema = TypeAdapter(model).json_schema()
        if model is Task:
            # Task.from_dict passes all nested llm keys to the dataclass constructor.
            schema["$defs"][LlmClientSettings.__name__]["additionalProperties"] = False
        elif model in (DiagnosisReport, SubmissionContext):
            field = "report" if model is DiagnosisReport else "diagnosis_report"
            schema["properties"][field]["pattern"] = r"\S"
        yield (
            SCHEMAS / Path(name).with_suffix(".schema.json"),
            {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                **schema,
            },
        )


if __name__ == "__main__":
    SCHEMAS.mkdir(exist_ok=True)
    for path, schema in schemas():
        path.write_text(json.dumps(schema, indent=2) + "\n", encoding="utf-8")
