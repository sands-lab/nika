from langchain.agents.middleware import before_model
from langchain_core.messages import HumanMessage, ToolMessage

from agent.byo.langgraph.middleware import (
    MAX_STEPS_EXCEEDED,
    message_text,
    react_recursion_limit,
)
from agent.byo.langgraph.phases.base import ReActPhase
from agent.llm.callbacks import AgentCallbackLogger
from agent.protocols import SUBMISSION
from agent.utils.loggers import MessageLogger
from agent.utils.reports import max_steps_report
from agent.utils.submission_context import submission_user_prompt
from agent.utils.template import SUBMIT_PROMPT_TEMPLATE


@before_model(can_jump_to=["end"])
def finish_accepted_submission(state, runtime):
    """A successful submit completes the phase without another model request."""
    last = state["messages"][-1]
    if (
        isinstance(last, ToolMessage)
        and last.name == "submit"
        and message_text(last).strip() == "Submission success."
    ):
        return {"jump_to": "end"}
    return None


class SubmissionPhase(ReActPhase):
    """LangChain ReAct worker for the submission phase."""

    name = SUBMISSION
    prompt = SUBMIT_PROMPT_TEMPLATE
    hooks = (finish_accepted_submission,)

    async def run(
        self,
        diagnosis_report: str,
        context: dict,
        *,
        trace_dir: str,
    ) -> str:
        """Answer from the frozen report with the task MCP ``submit`` tool."""
        await self.load_tools()
        cb = AgentCallbackLogger(phase=SUBMISSION, session_dir=trace_dir)
        try:
            result = await self.get_agent().ainvoke(
                {
                    "messages": [
                        HumanMessage(
                            content=submission_user_prompt(diagnosis_report, context)
                        )
                    ]
                },
                config={
                    "callbacks": [cb],
                    "recursion_limit": react_recursion_limit(self.max_steps),
                },
                debug=False,
            )
        except MAX_STEPS_EXCEEDED:
            # submit() records submission.json when called, so an answer may
            # already be on disk; the evaluator scores a missing one as "no
            # submission", which beats failing the whole case.
            return max_steps_report(
                MessageLogger(phase=SUBMISSION, session_dir=trace_dir),
                max_steps=self.max_steps,
                latest_text=cb.last_text,
            )
        return message_text(result["messages"][-1])
