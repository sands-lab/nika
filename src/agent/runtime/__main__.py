"""Run one phase of the task's agent: ``python -m agent.runtime <phase>``.

``diagnosis`` writes the report to ``report.json``. ``submission`` reads it
and ``submission_context.json``, both written by the host in between.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
from typing import TYPE_CHECKING

from agent.protocols import DIAGNOSIS, PHASES
from agent.runtime.contract import (
    CONTRACT_VERSION,
    ENV_WORKSPACE,
    REPORT_FILENAME,
    RUNTIME_ENV_FILENAME,
    SUBMISSION_CONTEXT_FILENAME,
    TASK_FILENAME,
    DiagnosisReport,
    SubmissionContext,
    is_report_text,
    is_text_map,
)
from agent.runtime.task import (
    Task,
    current_task,
    instantiate_agent,
    read_workspace_json,
    workspace_dir,
)

if TYPE_CHECKING:
    from agent.base import DiagnosisAgent


def _apply_runtime_env() -> None:
    path = workspace_dir() / RUNTIME_ENV_FILENAME
    if not path.is_file():
        return
    env = read_workspace_json(path)
    if not isinstance(env, dict):
        raise TypeError(f"Expected an object in {RUNTIME_ENV_FILENAME}")
    for key, value in env.items():
        if value is not None:
            os.environ[key] = str(value)
    # The interpreter already started: import roots (an added agent's project)
    # must also reach this process's sys.path.
    for root in os.environ.get("PYTHONPATH", "").split(os.pathsep):
        if root and root not in sys.path:
            sys.path.append(root)


def create_agent(task: Task) -> DiagnosisAgent:
    """Instantiate ``task.agent_class`` with the settings its constructor takes."""
    module_name, _, attr = task.agent_class.partition(":")
    agent_class = getattr(importlib.import_module(module_name), attr)
    return instantiate_agent(
        agent_class,
        session_id=task.session_id,
        model=task.model,
        llm_provider=task.llm_provider,
        max_steps=task.max_steps,
        reasoning_effort=task.reasoning_effort,
        max_tokens=task.max_tokens,
        stream_output=task.stream_output,
    )


def _load_task(phase: str) -> Task:
    task = None
    try:
        _apply_runtime_env()
        task = current_task()
        return task
    finally:
        workspace = workspace_dir()
        # Without an explicit workspace, task.json may belong to another app.
        if phase == DIAGNOSIS and (
            task is not None
            or (
                os.environ.get(ENV_WORKSPACE, "").strip()
                and (workspace / TASK_FILENAME).is_file()
            )
        ):
            (workspace / REPORT_FILENAME).unlink(missing_ok=True)


def main(phase: str) -> None:
    if phase not in PHASES:
        raise SystemExit(f"Usage: python -m agent.runtime {{{'|'.join(PHASES)}}}")
    task = _load_task(phase)
    workspace = workspace_dir()
    if phase == DIAGNOSIS:
        agent = create_agent(task)
        report = DiagnosisReport(
            contract_version=CONTRACT_VERSION,
            report=asyncio.run(agent.run_diagnosis(task.task_description)),
        )
        (workspace / REPORT_FILENAME).write_text(
            json.dumps(report, ensure_ascii=False), encoding="utf-8"
        )
        return
    frozen: DiagnosisReport = read_workspace_json(workspace / REPORT_FILENAME)
    if not isinstance(frozen, dict) or not is_report_text(frozen.get("report")):
        raise TypeError(f"Expected a nonblank report in {REPORT_FILENAME}")
    context: SubmissionContext = read_workspace_json(
        workspace / SUBMISSION_CONTEXT_FILENAME
    )
    if not isinstance(context, dict) or not is_report_text(
        context.get("diagnosis_report")
    ):
        raise TypeError(
            f"Expected a nonblank diagnosis_report in {SUBMISSION_CONTEXT_FILENAME}"
        )
    for key in ("fault_ontology", "resources"):
        rows = context.get(key)
        if not isinstance(rows, list) or not all(map(is_text_map, rows)):
            raise TypeError(f"Invalid {key} in {SUBMISSION_CONTEXT_FILENAME}")
    if context["diagnosis_report"] != frozen["report"]:
        raise ValueError(
            f"{SUBMISSION_CONTEXT_FILENAME} does not match {REPORT_FILENAME}"
        )
    agent = create_agent(task)
    asyncio.run(agent.run_submission(frozen["report"], dict(context)))


if __name__ == "__main__":
    try:
        main(sys.argv[1] if len(sys.argv) > 1 else "")
    except Exception as exc:
        print(f"Agent runner failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
