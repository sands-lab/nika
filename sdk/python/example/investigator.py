"""Inspect one leaf in the small Clos task and inherit structured submission."""

from uuid import uuid4

from agent import DiagnosisAgent
from agent.utils.loggers import tool_event_payload


class Investigator(DiagnosisAgent):
    async def diagnose(self, task_description: str) -> str:
        import httpx
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        connection = self.diagnosis_mcp_config()["kathara_base_mcp_server"]
        logger = self.message_logger()
        arguments = {"host_name": "leaf_1", "command": "ip -brief link"}
        event = tool_event_payload(
            name="exec_shell", input=arguments, tool_call_id=uuid4().hex
        )
        async with httpx.AsyncClient(
            headers=connection["headers"], timeout=httpx.Timeout(30, read=300)
        ) as http:
            async with streamable_http_client(connection["url"], http_client=http) as (
                read,
                write,
                _,
            ):
                async with ClientSession(
                    read, write, **connection.get("session_kwargs", {})
                ) as client:
                    await client.initialize()
                    tools = await client.list_tools()
                    if not any(tool.name == "exec_shell" for tool in tools.tools):
                        raise RuntimeError("The session does not offer exec_shell")
                    logger.log("tool_start", event)
                    try:
                        result = await client.call_tool(
                            "exec_shell", arguments=arguments
                        )
                        output = "\n".join(
                            block.text
                            for block in result.content
                            if block.type == "text"
                        )
                        if result.isError:
                            raise RuntimeError(output or "exec_shell failed")
                    except Exception as exc:
                        logger.log("tool_error", {**event, "error": str(exc)})
                        raise
                    logger.log(
                        "tool_end",
                        {**event, "output": output, "output_type": "tool_result"},
                    )
        if not output.strip():
            raise RuntimeError("No interface state returned for leaf_1")
        return f"Interface state on leaf_1 (other nodes unchecked):\n{output}"
