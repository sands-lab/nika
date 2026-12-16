from agent.base import DiagnosisAgent


class Preview(DiagnosisAgent):
    async def diagnose(self, task_description: str) -> str:
        return task_description
