"""Map a frozen diagnosis report to a single submission.

Each independent model votes once for its most frequent valid answer.
Only the task MCP tool records the winning answer. See specs/agent-integration.md
for the submission boundary, trace events and voting contract.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from textwrap import dedent
from typing import TYPE_CHECKING, Any

from agent.protocols import SUBMISSION
from agent.runtime.contract import ERROR_PREFIX
from nika.evaluator.traces import (
    ModelCallTracer,
    TraceLogger,
    message_text,
    tool_event_payload,
)

if TYPE_CHECKING:
    from langchain_core.runnables import Runnable

    from nika.run_config.schema import AgentSubmissionSettings

# Model calls per sample: the first answer plus one corrective retry.
_ATTEMPTS_PER_SAMPLE = 2

MAP_REPORT_PROMPT = dedent("""\
    You are an expert network engineer.
    Map a frozen network diagnosis report to the benchmark answer format.
    You are given the report, a fault ontology, and a canonical resource
    inventory. Do not investigate again or revise the report; answer only from
    what it states. Reply with one JSON object and nothing else:
    {"is_anomaly": true, "root_causes": [{"resource_id": "<inventory id>", "fault_type": "<ontology id>"}]}
    Each fault ontology entry has an ``id``, a short ``description`` of what
    that id means, and an ``owner_kind``. Each fault_type must be an exact
    ontology ``id`` (never an owner_kind, description, or natural-language
    alias), and each resource_id must be an exact inventory id. Do not invent
    ids. If the report finds no fault, reply
    {"is_anomaly": false, "root_causes": []}.\
""").strip()


def map_report_user_prompt(diagnosis_report: str, context: dict[str, Any]) -> str:
    """User turn of a mapping call: the report and the frozen submission context."""
    frozen = json.dumps(
        {
            "fault_ontology": context["fault_ontology"],
            "resources": context["resources"],
        },
        sort_keys=True,
    )
    return (
        f"Diagnosis report:\n{diagnosis_report}\n"
        f"Frozen submission context (do not query the network):\n{frozen}"
    )


def parse_answer(
    text: str, *, catalog_ids: set[str], fault_types: set[str]
) -> tuple[dict[str, Any] | None, str]:
    """Return ``(answer, "")`` for a valid JSON answer, else ``(None, error)``."""
    from nika.mcp.servers.common.task_server import validate_root_cause_choices

    # A reply may contain prose, fenced examples and a final revised answer.
    decoder = json.JSONDecoder()
    raw, offset = None, 0
    while (start := text.find("{", offset)) != -1:
        try:
            value, offset = decoder.raw_decode(text, start)
        except ValueError:
            offset = start + 1
            continue
        except RecursionError:
            return None, "JSON nesting is too deep."
        if "is_anomaly" in value:
            raw = value
    if raw is None:
        return None, "no JSON object with is_anomaly found."
    if type(raw.get("is_anomaly")) is not bool:
        return None, "is_anomaly must be a boolean."
    causes = raw.get("root_causes") or []
    if not isinstance(causes, list):
        return None, "root_causes must be a list."
    if raw["is_anomaly"] != bool(causes):
        return None, "root_causes must be non-empty exactly when is_anomaly is true."
    parsed, errors = validate_root_cause_choices(
        causes, catalog_ids=catalog_ids, fault_types=fault_types
    )
    if errors:
        return None, " ".join(errors)
    pairs = sorted({(c["resource_id"], c["fault_type"]) for c in parsed})
    return {
        "is_anomaly": raw["is_anomaly"],
        "root_causes": [{"resource_id": r, "fault_type": f} for r, f in pairs],
    }, ""


def vote(
    answers: list[dict[str, Any] | None], *, weights: list[float] | None = None
) -> list[dict[str, Any]]:
    """Rank whole answers by support. Only model votes have weights and indices."""
    supporters: dict[str, list[int]] = {}
    for index, answer in enumerate(answers, 1):
        if answer is not None:
            supporters.setdefault(json.dumps(answer, sort_keys=True), []).append(index)

    def rank(key: str) -> tuple[int, float]:
        indices = supporters[key]
        priority = max(weights[i - 1] for i in indices) if weights is not None else 0
        return len(indices), priority

    # Stable sorting breaks the remaining ties by first sample or mapper.
    tally = []
    for key in sorted(supporters, key=rank, reverse=True):
        indices = supporters[key]
        entry: dict[str, Any] = {"answer": json.loads(key), "count": len(indices)}
        if weights is not None:
            entry["models"] = indices
        tally.append(entry)
    return tally


def agree(
    model_answers: list[dict[str, Any] | None],
    weights: list[float],
    *,
    min_agreement: int = 1,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Each model contributes at most one vote to the agreement threshold."""
    tally = vote(model_answers, weights=weights)
    if not tally or tally[0]["count"] < min_agreement:
        return None, tally
    return tally[0]["answer"], tally


@dataclass
class MapperModel:
    """One mapping model and its sampling settings."""

    llm: Runnable
    provider: str
    model: str
    samples: int = 1
    temperature: float | None = None
    weight: float = 1.0

    def trace_fields(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "samples": self.samples,
            "temperature": self.temperature,
        }

    async def map_report(
        self,
        prompt: str,
        *,
        catalog: dict[str, set[str]],
        logger: TraceLogger,
        index: int | None,
    ) -> dict[str, Any] | None:
        """Sample independently and return this model's single vote or abstention."""
        from langchain_core.callbacks.base import BaseCallbackHandler
        from langchain_core.messages import HumanMessage, SystemMessage

        label = (
            {"mapper": index, "provider": self.provider, "model": self.model}
            if index is not None
            else {}
        )
        prefix = f"{self.model}: " if label else ""
        per_sample = []
        for sample in range(1, self.samples + 1):
            messages: list[Any] = [
                SystemMessage(content=MAP_REPORT_PROMPT),
                HumanMessage(content=prompt),
            ]
            callbacks: list[BaseCallbackHandler] = [ModelCallTracer(logger)]
            answer: dict[str, Any] | None = None
            for attempt in range(1, _ATTEMPTS_PER_SAMPLE + 1):
                reply, text, answer = None, None, None
                try:
                    reply = await self.llm.ainvoke(
                        messages, config={"callbacks": callbacks}
                    )
                    text = message_text(reply)
                except Exception as exc:  # noqa: BLE001 - other samples can still vote
                    error = f"model call failed: {type(exc).__name__}: {exc}"
                else:
                    answer, error = parse_answer(text, **catalog)
                logger.log(
                    "submission_sample",
                    {
                        **label,
                        "sample": sample,
                        "attempt": attempt,
                        "text": text,
                        "answer": answer,
                        "error": error or None,
                        "message": f"{prefix}sample {sample} attempt {attempt}: "
                        + ("valid" if answer is not None else f"invalid ({error})"),
                    },
                )
                if (
                    reply is None
                    or answer is not None
                    or attempt == _ATTEMPTS_PER_SAMPLE
                ):
                    break
                messages += [
                    reply,
                    HumanMessage(
                        content=f"Invalid answer: {error} Reply with the corrected "
                        "JSON object only."
                    ),
                ]
            per_sample.append(answer)

        votes = vote(per_sample)
        valid = sum(v["count"] for v in votes)
        chosen = votes[0]["answer"] if votes else None
        logger.log(
            "submission_vote",
            {
                **label,
                "answers": per_sample,
                "votes": votes,
                "chosen": chosen,
                "message": f"{prefix}{valid}/{self.samples} valid sample(s)",
            },
        )
        return chosen


@dataclass
class ReportMapper:
    """Unstructured submission: map the frozen report with a configured model.

    Build it before entering the agent's provider environment
    (:meth:`from_settings`): the chat client keeps the submission provider's
    credentials, which the agent's environment may clear. :meth:`run` is the
    whole submission phase; :meth:`submit` maps and records the answer.
    """

    models: list[MapperModel]
    min_agreement: int = 1

    @classmethod
    def from_settings(
        cls, settings: AgentSubmissionSettings, *, max_tokens: int | None = None
    ) -> ReportMapper | None:
        """Return the mapper for ``mode: unstructured``, else ``None``."""
        if settings.mode != "unstructured":
            return None
        from nika.evaluator.model_client import load_model

        models = []
        for mapper in settings.mapper_settings():
            llm: Runnable = load_model(
                mapper.provider,
                mapper.model,
                max_tokens=max_tokens,
                base_url=mapper.base_url,
            )
            if mapper.temperature is not None:
                llm = llm.bind(temperature=mapper.temperature)
            models.append(
                MapperModel(llm=llm, **mapper.model_dump(exclude={"base_url"}))
            )
        return cls(models=models, min_agreement=settings.min_agreement)

    def trace_fields(self) -> dict[str, Any]:
        if len(self.models) == 1:
            return {"submission_mode": "unstructured", **self.models[0].trace_fields()}
        return {
            "submission_mode": "unstructured",
            "mappers": [{**m.trace_fields(), "weight": m.weight} for m in self.models],
            "min_agreement": self.min_agreement,
        }

    async def run(
        self,
        diagnosis_report: str,
        context: dict[str, Any],
        *,
        session_id: str,
        scenario_name: str,
        trace_dir: str,
        stream_output: bool,
    ) -> str:
        """Run the submission phase between its ``agent_start`` and ``agent_done`` / ``agent_error`` rows.

        A result starting with ``ERROR:`` is logged and returned for scoring.
        """
        logger = TraceLogger(SUBMISSION, trace_dir)
        _print_phase(stream_output, "recording structured result")
        logger.log_agent_start(**self.trace_fields())
        try:
            result = await self.submit(
                diagnosis_report,
                context,
                session_id=session_id,
                scenario_name=scenario_name,
                trace_dir=trace_dir,
                stream_output=stream_output,
            )
        except BaseException as exc:
            logger.log_agent_error(exc)
            _print_phase(stream_output, f"failed ({str(exc)[:120]})")
            raise
        if result.startswith(ERROR_PREFIX):
            logger.log_agent_error(result)
            _print_phase(stream_output, f"failed ({result[:120]})")
        else:
            logger.log_agent_done(result_length=len(result))
            _print_phase(stream_output, "completed")
        return result

    async def submit(
        self,
        diagnosis_report: str,
        context: dict[str, Any],
        *,
        session_id: str,
        scenario_name: str,
        trace_dir: str,
        stream_output: bool = False,
    ) -> str:
        # Snapshot once before the first await. Each sample owns its message history.
        prompt = map_report_user_prompt(diagnosis_report, context)
        catalog = {
            "catalog_ids": {
                str(item["id"])
                for item in context["resources"]
                if isinstance(item, dict) and item.get("id")
            },
            "fault_types": {
                str(item.get("id")) if isinstance(item, dict) else str(item)
                for item in context["fault_ontology"]
            },
        }
        logger = TraceLogger(SUBMISSION, trace_dir, echo=stream_output)
        several = len(self.models) > 1
        model_answers = [
            await mapper.map_report(
                prompt, catalog=catalog, logger=logger, index=index if several else None
            )
            for index, mapper in enumerate(self.models, start=1)
        ]
        if not several:
            chosen = model_answers[0]
            if chosen is None:
                samples = self.models[0].samples
                return f"{ERROR_PREFIX} no valid answer in {samples} sample(s)"
        else:
            chosen, tally = agree(
                model_answers,
                [m.weight for m in self.models],
                min_agreement=self.min_agreement,
            )
            agreeing = tally[0]["count"] if tally else 0
            logger.log(
                "submission_agreement",
                {
                    "answers": model_answers,
                    "votes": tally,
                    "min_agreement": self.min_agreement,
                    "chosen": chosen,
                    "message": f"{agreeing}/{len(self.models)} model(s) agree "
                    f"(min_agreement {self.min_agreement})",
                },
            )
            if chosen is None:
                return (
                    f"{ERROR_PREFIX} no answer reached min_agreement "
                    f"{self.min_agreement}: at most {agreeing} of "
                    f"{len(self.models)} model(s) agree"
                )
        return await _record(
            chosen, session_id=session_id, scenario_name=scenario_name, logger=logger
        )


def _print_phase(stream_output: bool, message: str) -> None:
    if not stream_output:
        return
    message = message.encode("utf-8", "backslashreplace").decode("utf-8")
    banner = f" [{SUBMISSION.upper()}] {message} "
    width = max(60, len(banner) + 4)
    print(f"\n{'=' * width}", file=sys.stderr, flush=True)
    print(banner.center(width), file=sys.stderr, flush=True)
    print(f"{'=' * width}\n", file=sys.stderr, flush=True)


async def _record(
    answer: dict[str, Any], *, session_id: str, scenario_name: str, logger: TraceLogger
) -> str:
    """Record *answer* through the task MCP ``submit`` tool."""
    from langchain_core.tools import ToolException
    from langchain_mcp_adapters.client import MultiServerMCPClient

    from nika.agents.mcp_config import load_session_mcp_config

    config = load_session_mcp_config(session_id, scenario_name, phase=SUBMISSION)
    tools = {
        t.name: t
        for t in await MultiServerMCPClient(
            config, handle_tool_errors=False
        ).get_tools()
    }
    call = {"name": "submit", "input": answer, "tool_call_id": "nika-submit"}
    logger.log("tool_start", tool_event_payload(**call))
    try:
        output = str(await tools["submit"].ainvoke(answer))
    except ToolException as exc:
        logger.log("tool_error", tool_event_payload(**call, error=str(exc)))
        return f"{ERROR_PREFIX} submit failed for the mapped answer: {exc}"
    logger.log("tool_end", tool_event_payload(**call, output=output))
    if "Submission success" not in output:
        return f"{ERROR_PREFIX} submit rejected the mapped answer: {output}"
    return f"Submitted: {json.dumps(answer, sort_keys=True)}"
