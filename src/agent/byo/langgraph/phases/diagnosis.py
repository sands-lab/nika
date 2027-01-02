from agent.byo.langgraph.phases.base import ReActPhase
from agent.protocols import DIAGNOSIS
from agent.utils.template import OVERALL_DIAGNOSIS_PROMPT


class DiagnosisPhase(ReActPhase):
    name = DIAGNOSIS
    prompt = OVERALL_DIAGNOSIS_PROMPT
