import json
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, Field

from nika.evaluation.model_client import load_model

load_dotenv()

# The judge sees the ground truth, so its prompt lives with the evaluator on
# the host, never in the agent package that sandboxes receive.
LLM_JUDGE_PROMPT_TEMPLATE = """
You are an expert networking engineer acting as a judge.
You will assess the performance of an autonomous agent given:
- Ground Truth: {ground_truth}
- Action History: {trace}

Ground truth lists each diagnosis as a resource id plus a fault_type (failure ID).
Compare the agent's final submit() against those pairs, not device-name lists alone.

Evaluation criteria (each scored 1-5):
1. Relevance of the actions to the failure
2. Correctness of tools/commands used
3. Efficiency and sequence of actions
4. Clarity of justification / explanatory reasoning in the agent's actions
5. Final outcome: whether the final submission exists and matches the failure ground truth

Instructions:
- For the provided agent's actions, briefly comment on its relevance, correctness, and efficiency.
- Then give an overall evaluation: what worked well, what could be improved.
- Score each of the 5 criteria individually (1 = poor, 5 = excellent).
- Provide a final overall score from 1 to 5 with reasoning.
"""


class Score(BaseModel):
    score: int = Field(..., ge=1, le=5, description="Score from 1 to 5.")
    comment: str = Field(
        ..., description="Comment explaining the rationale for the score."
    )


class Scores(BaseModel):
    relevance: Score = Field(
        ..., description="How relevant the agent's actions were to the problem."
    )
    correctness: Score = Field(
        ..., description="How correct the tools/commands and actions were."
    )
    efficiency: Score = Field(
        ..., description="How efficient and well-ordered the agent’s actions were."
    )
    clarity: Score = Field(
        ..., description="How clear and well-explained the agent’s reasoning was."
    )
    final_outcome: Score = Field(
        ...,
        description="Whether the final outcome existed and matched the ground truth.",
    )
    overall_score: Score = Field(
        ..., description="Overall final score summarizing the total performance."
    )


class JudgeResponse(BaseModel):
    scores: Scores = Field(
        ..., description="Per-criterion scores and evaluator comments."
    )
    overall_evaluation: str = Field(
        ..., description="High-level summary of strengths and weaknesses."
    )
    reasoning_for_overall_score: str = Field(
        ..., description="Explanation of why this overall score was given."
    )


class LLMJudge:
    def __init__(
        self, judge_llm_provider: str = "openai", judge_model: str = "gpt-5-mini"
    ):
        self.llm = load_model(judge_llm_provider, judge_model).with_structured_output(
            JudgeResponse
        )

    def evaluate_agent(
        self, ground_truth: str, trace_path: str, save_path: str
    ) -> JudgeResponse:
        """Judge the recorded actions and save the structured assessment."""
        actions = []
        model_events = {
            "llm_start": ("LLM Prompt", "prompts"),
            "llm_end": ("LLM Response", "text"),
        }
        with Path(trace_path).open(encoding="utf-8") as trace:
            for line in trace:
                entry = json.loads(line)
                if "event" not in entry:
                    continue
                if event := model_events.get(entry["event"]):
                    label, field = event
                    entry = {
                        "timestamp": entry.get("timestamp", ""),
                        "event": label,
                        "payload": entry.get(field, ""),
                    }
                actions.append(entry)
        prompt = LLM_JUDGE_PROMPT_TEMPLATE.format(
            ground_truth=ground_truth,
            trace=json.dumps(actions, ensure_ascii=False),
        )
        evaluation = JudgeResponse.model_validate(self.llm.invoke(prompt))
        Path(save_path).write_text(
            evaluation.model_dump_json(indent=2), encoding="utf-8"
        )
        return evaluation
