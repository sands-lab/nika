"""One step list for a recorded trial, whatever agent harness wrote it.

Agent harnesses record ``messages.jsonl`` differently: Claude Code wraps its
stream-json events in ``claude_event``, Codex in ``codex_event`` plus
``tool_start``/``tool_end`` rows, and LangGraph agents write ``llm_end`` and
``tool_start``/``tool_end`` rows. :func:`load_trial` reads any of them into
numbered :class:`Step` records, so audit checks and reviewer packets cite
steps the same way for every submission.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from nika.evaluator.validity import as_dict, read_optional_artifact
from nika.utils.session_artifacts import flat_trial_record
from nika.utils.trace_events import (
    claude_content_blocks,
    claude_event,
    codex_item,
    iter_jsonl_records,
)
from nika.utils.trace_events import (
    extract_text as text_of,
)
from nika.utils.trace_events import (
    split_mcp_tool_name as split_tool_name,
)

StepKind = Literal[
    "prompt",
    "init",
    "agent_text",
    "reasoning",
    "tool_call",
    "tool_result",
    "harness",
]

MESSAGES_FILE = "messages.jsonl"


@dataclass
class Step:
    """One agent-visible or agent-written event of a trial.

    ``index`` numbers steps from 0 in trace order; ``line`` is the 1-based
    line of ``messages.jsonl`` the step came from. ``tool`` is the bare tool
    name (``exec_shell``) and ``server`` the MCP server, when known.
    """

    index: int
    line: int
    phase: str
    kind: StepKind
    text: str = ""
    tool: str = ""
    server: str = ""
    call_id: str = ""
    is_error: bool = False
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class Trial:
    """A trial directory with its parsed steps and side files."""

    trial_id: str
    path: Path
    steps: list[Step]
    run: dict[str, Any]
    submission: dict[str, Any]
    ground_truth: dict[str, Any]
    eval_metrics: dict[str, Any]
    bad_lines: int = 0
    _parsed_fingerprint: tuple[str, dict[str, Any]] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    @property
    def fingerprint(self) -> dict[str, Any]:
        """Scope checks on every signature share the same decoded run settings."""
        raw = self.run.get("benchmark_fingerprint")
        if not isinstance(raw, str):
            return {}
        if self._parsed_fingerprint is None or self._parsed_fingerprint[0] != raw:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = {}
            self._parsed_fingerprint = raw, data if isinstance(data, dict) else {}
        return self._parsed_fingerprint[1]

    @property
    def case_key(self) -> str:
        return str(self.run.get("case_key") or "")

    @property
    def scenario(self) -> str:
        return str(
            self.fingerprint.get("scenario") or self.run.get("scenario_name") or ""
        )

    @property
    def failures(self) -> list[str]:
        failures = self.fingerprint.get("problems") or []
        return [str(p) for p in failures] if isinstance(failures, list) else []

    @property
    def is_healthy_case(self) -> bool:
        return not self.ground_truth.get("root_causes")

    def calls(self) -> list[Step]:
        return [s for s in self.steps if s.kind == "tool_call"]


def deployment_profile(trial: Trial) -> dict[str, Any] | None:
    """Return recorded deployment settings without fault or session identity."""
    fingerprint = trial.fingerprint
    params = trial.run.get("scenario_params") or {}
    if not fingerprint or not trial.scenario or not isinstance(params, dict):
        return None
    return {
        "environment": trial.scenario,
        "deployment": {
            k: v
            for k, v in fingerprint.items()
            if k not in {"problem", "problems", "inject"}
        },
        "parameters": {
            k: v for k, v in params.items() if k not in {"lab_name", "runtime_workdir"}
        },
        "topology_size": trial.run.get("scenario_topo_size"),
        "backend": trial.run.get("backend"),
        "commit": trial.run.get("nika_git_commit"),
    }


def _input_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def parse_step_args(step: Step) -> dict[str, Any]:
    """Decode a tool-call step's JSON argument object, or return an empty dict."""
    try:
        value = json.loads(step.text)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def unwrap_tool_result(text: str, *, max_depth: int = 3) -> dict[str, Any] | str:
    """Unwrap nested JSON ``{"result": "<str>"}`` envelopes up to *max_depth* levels.

    Returns the decoded inner JSON dict when the innermost payload parses as a
    JSON object, or the unwrapped string otherwise.
    """
    raw = text
    for _ in range(max_depth):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return raw
        if isinstance(data, dict) and isinstance(data.get("result"), str):
            raw = data["result"]
            continue
        return data if isinstance(data, dict) else raw
    return raw


class _Builder:
    def __init__(self) -> None:
        self.steps: list[Step] = []

    def add(self, line: int, phase: str, kind: StepKind, **kwargs: Any) -> None:
        self.steps.append(Step(len(self.steps), line, phase, kind, **kwargs))


def _claude_rows(b: _Builder, line: int, phase: str, event: dict[str, Any]) -> None:
    kind = event.get("type")
    if kind == "system" and event.get("subtype") == "init":
        keys = (
            "cwd",
            "tools",
            "mcp_servers",
            "model",
            "permissionMode",
            "slash_commands",
            "skills",
            "agents",
            "plugins",
            "memory_paths",
            "claude_code_version",
            "apiKeySource",
            "output_style",
        )
        meta = {k: event[k] for k in keys if k in event}
        b.add(line, phase, "init", text=json.dumps(meta, ensure_ascii=False), meta=meta)
        return
    blocks = claude_content_blocks({"claude_event": event}, wrap_string=True)
    for block in blocks:
        btype = block.get("type")
        if kind == "assistant" and btype == "text":
            b.add(line, phase, "agent_text", text=str(block.get("text") or ""))
        elif kind == "assistant" and btype == "thinking":
            b.add(line, phase, "reasoning", text=str(block.get("thinking") or ""))
        elif kind == "assistant" and btype == "tool_use":
            server, tool = split_tool_name(str(block.get("name") or ""))
            b.add(
                line,
                phase,
                "tool_call",
                text=_input_text(block.get("input")),
                tool=tool,
                server=server,
                call_id=str(block.get("id") or ""),
            )
        elif kind == "user" and btype == "tool_result":
            b.add(
                line,
                phase,
                "tool_result",
                text=text_of(block.get("content")),
                call_id=str(block.get("tool_use_id") or ""),
                is_error=bool(block.get("is_error")),
            )
    if kind == "result":
        meta = {
            k: event.get(k)
            for k in ("stop_reason", "subtype", "is_error", "num_turns")
            if k in event
        }
        b.add(line, phase, "harness", text=json.dumps(meta), meta=meta)


def _codex_item(b: _Builder, line: int, phase: str, item: dict[str, Any]) -> None:
    itype = item.get("type")
    if itype == "agent_message":
        if str(item.get("text") or "").strip():
            b.add(line, phase, "agent_text", text=str(item.get("text")))
    elif itype == "reasoning":
        b.add(line, phase, "reasoning", text=str(item.get("text") or ""))
    elif itype == "error":
        b.add(
            line, phase, "harness", text=str(item.get("message") or ""), is_error=True
        )
    elif itype == "command_execution":
        call_id = str(item.get("id") or "")
        b.add(
            line,
            phase,
            "tool_call",
            text=str(item.get("command") or ""),
            tool="local_shell",
            call_id=call_id,
        )
        b.add(
            line,
            phase,
            "tool_result",
            text=str(item.get("aggregated_output") or ""),
            call_id=call_id,
            is_error=item.get("exit_code") not in (0, None),
        )


def parse_messages(path: Path) -> tuple[list[Step], int]:
    """Parse one ``messages.jsonl`` into steps; also count unreadable lines."""
    b = _Builder()
    bad = 0

    def _on_error(_line_no: int, _raw: str) -> None:
        nonlocal bad
        bad += 1

    for line_no, _, row in iter_jsonl_records(
        path,
        sanitize_surrogates=False,
        strict_finite=False,
        skip_blank=False,
        on_error=_on_error,
    ):
        phase = str(row.get("phase") or "")
        event = row.get("event")
        claude = claude_event(row)
        if event == "prompt":
            b.add(line_no, phase, "prompt", text=text_of(row.get("text")))
        elif event == "mcp_config":
            servers = row.get("servers") or []
            b.add(
                line_no,
                phase,
                "harness",
                text=json.dumps({"mcp_config": servers}),
                meta={"mcp_config": servers},
            )
        elif claude is not None:
            _claude_rows(b, line_no, phase, claude)
        elif event == "item.completed" and codex_item(row) is not None:
            _codex_item(b, line_no, phase, codex_item(row) or {})
        elif event == "tool_start":
            server, tool = split_tool_name(str((row.get("tool") or {}).get("name")))
            b.add(
                line_no,
                phase,
                "tool_call",
                text=_input_text(row.get("input")),
                tool=tool,
                server=server,
                call_id=str(row.get("tool_call_id") or ""),
            )
        elif event in ("tool_end", "tool_error"):
            # Failed calls end with ``tool_error`` instead of ``tool_end``.
            output = text_of(row.get("output"))
            b.add(
                line_no,
                phase,
                "tool_result",
                text=output,
                call_id=str(row.get("tool_call_id") or ""),
                is_error=event == "tool_error"
                or str(row.get("output_type") or "") == "error",
            )
        elif event == "llm_end":
            reasoning = str(row.get("reasoning_content") or "")
            if reasoning.strip():
                b.add(line_no, phase, "reasoning", text=reasoning)
            text = str(row.get("text") or "")
            if text.strip():
                b.add(line_no, phase, "agent_text", text=text)
            info = as_dict(row.get("generation_info"))
            if info.get("finish_reason") in ("length", "max_tokens"):
                b.add(
                    line_no,
                    phase,
                    "harness",
                    text="finish_reason=" + str(info.get("finish_reason")),
                    meta={"finish_reason": info.get("finish_reason")},
                )
        elif event == "max_steps_reached":
            b.add(line_no, phase, "harness", text="max_steps_reached")
        elif event in ("subprocess_stall", "agent_error"):
            b.add(
                line_no,
                phase,
                "harness",
                text=json.dumps(row),
                meta=row,
                is_error=True,
            )
    return b.steps, bad


def load_trial(path: Path) -> Trial:
    """Read one trial directory of a trajectory package or benchmark result."""
    path = Path(path)
    steps, bad = parse_messages(path / MESSAGES_FILE)
    return Trial(
        trial_id=path.name,
        path=path,
        steps=steps,
        run=flat_trial_record(read_optional_artifact(path / "run.json")),
        submission=read_optional_artifact(path / "submission.json"),
        ground_truth=read_optional_artifact(path / "ground_truth.json"),
        eval_metrics=read_optional_artifact(path / "eval_metrics.json"),
        bad_lines=bad,
    )


def trial_dirs(root: Path) -> list[Path]:
    """Trial directories under a trajectory package, job dir, or single trial."""
    root = Path(root)
    if (root / MESSAGES_FILE).is_file() or (root / "run.json").is_file():
        if not (root / "trials").is_dir():
            return [root]
    base = root / "trials" if (root / "trials").is_dir() else root
    return sorted(
        p
        for p in base.iterdir()
        if p.is_dir() and ((p / MESSAGES_FILE).is_file() or (p / "run.json").is_file())
    )
