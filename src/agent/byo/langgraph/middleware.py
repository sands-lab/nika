"""LangChain agent middleware and limits shared by the LangGraph phases.

The default structured submission (:mod:`agent.submission`) runs the same
submission graph for agents that implement only ``diagnose``.
"""

from __future__ import annotations

from typing import Any, TypeGuard

from langchain.agents.middleware import (
    AgentMiddleware,
    AgentState,
    ModelCallLimitMiddleware,
    hook_config,
)
from langchain.agents.middleware.model_call_limit import (
    ModelCallLimitExceededError,
    ModelCallLimitState,
)
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.errors import GraphRecursionError
from langgraph.runtime import Runtime

from agent.utils.loggers import message_text as message_text

# Binding LLM-turn limit is ModelCallLimitMiddleware(run_limit=max_steps).
# create_agent may count before_model/model/after_model/tools as separate
# recursion steps, so keep recursion_limit as a loose backstop only.
_RECURSION_STEPS_PER_LLM_TURN = 6
_RECURSION_LIMIT_SLACK = 10

MAX_STEPS_EXCEEDED = (GraphRecursionError, ModelCallLimitExceededError)


class ModelTurnBudget(AgentMiddleware):
    """Expose the call limiter's private counters through LangChain's AgentState hooks."""

    state_schema = ModelCallLimitState

    def __init__(self, max_steps: int):
        self.limit = ModelCallLimitMiddleware(
            run_limit=max_steps, exit_behavior="error"
        )

    @property
    def name(self) -> str:
        return self.limit.name

    @hook_config(can_jump_to=["end"])
    def before_model(self, state: AgentState, runtime: Runtime):
        return self.limit.before_model(ModelCallLimitState(**state), runtime)

    def after_model(self, state: AgentState, runtime: Runtime):
        return self.limit.after_model(ModelCallLimitState(**state), runtime)


def react_recursion_limit(max_steps: int) -> int:
    return max_steps * _RECURSION_STEPS_PER_LLM_TURN + _RECURSION_LIMIT_SLACK


# Consecutive unfinished turns to re-prompt before letting the phase end.
MAX_TRUNCATION_RETRIES = 2

TRUNCATION_NUDGE = (
    "Your previous response ended (or was cut off at the output token limit) "
    "before it produced a usable tool call or a final answer. Correct any "
    "malformed JSON tool arguments and retry the tool. Otherwise reason more briefly, "
    "then either call the next tool or give your final answer."
)


def _is_unfinished(message: Any) -> TypeGuard[AIMessage]:
    """True for malformed tool calls or an unfinished turn without usable tools.

    Qwen-style reasoning models sometimes stop (``finish_reason=stop``) while
    still inside their reasoning, leaving no answer text at all.
    """
    if not isinstance(message, AIMessage) or message.tool_calls:
        return False
    if message.invalid_tool_calls:
        return True
    if message.response_metadata.get("finish_reason") == "length":
        return True
    return not message.text.strip()


class TruncationRetryMiddleware(AgentMiddleware):
    """Re-prompt unfinished turns and malformed tool calls within the turn budget.

    ``create_agent`` treats any turn without tool calls as the final answer, so
    a reasoning model that spends its whole output budget thinking, or stops
    mid-reasoning, would end the phase with an empty answer. Malformed tool
    calls receive error feedback with their original IDs. List it before
    ``ModelCallLimitMiddleware`` so the limit counts each unfinished turn and
    retries use ``max_steps``.
    """

    @hook_config(can_jump_to=["model"])
    def after_model(self, state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
        messages = state["messages"]
        if not messages:
            return None
        last = messages[-1]
        if not _is_unfinished(last):
            return None
        retries = 0
        turns = [m for m in messages if not isinstance(m, ToolMessage)]
        for prev, message in zip(turns[-3::-2], turns[-2::-2], strict=False):
            if not (
                isinstance(message, HumanMessage)
                and message.content == TRUNCATION_NUDGE
                and _is_unfinished(prev)
            ):
                break
            retries += 1
        if retries >= MAX_TRUNCATION_RETRIES:
            return None
        return {
            "messages": [
                *(
                    ToolMessage(
                        content="Error: tool arguments are not valid JSON. Correct them and retry.",
                        tool_call_id=call["id"],
                        name=call.get("name"),
                        status="error",
                    )
                    for call in last.invalid_tool_calls
                    if call.get("id")
                ),
                HumanMessage(content=TRUNCATION_NUDGE),
            ],
            "jump_to": "model",
        }
