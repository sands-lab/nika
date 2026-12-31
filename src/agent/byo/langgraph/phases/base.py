from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.sessions import Connection, StreamableHttpConnection

from agent.byo.langgraph.middleware import ModelTurnBudget, TruncationRetryMiddleware
from agent.llm.model_factory import load_model
from agent.utils.mcp_client import harden_mcp_tools, session_mcp_config


class ReActPhase:
    """Run one phase with its own MCP tools and model-call budget."""

    name: str
    prompt: str
    hooks: tuple[AgentMiddleware, ...] = ()

    def __init__(
        self,
        llm_provider: str = "openai",
        model: str = "gpt-5-mini",
        reasoning_effort: str | None = None,
        max_tokens: int | None = None,
        max_steps: int = 20,
    ):
        connections: dict[str, Connection] = {}
        for name, config in session_mcp_config(self.name).items():
            # The adapter calls the task's HTTP transport streamable_http.
            connection = StreamableHttpConnection(
                transport="streamable_http",
                url=config["url"],
                headers=config["headers"],
            )
            if "session_kwargs" in config:
                connection["session_kwargs"] = config["session_kwargs"]
            connections[name] = connection
        self.client = MultiServerMCPClient(connections=connections)
        self.tools: list[BaseTool] | None = None
        self.max_steps = max_steps
        self.llm = load_model(
            llm_provider=llm_provider,
            model=model,
            reasoning_effort=reasoning_effort,
            max_tokens=max_tokens,
        )

    async def load_tools(self) -> None:
        self.tools = await self.client.get_tools()
        harden_mcp_tools(self.tools)
        for tool in self.tools:
            # Override langchain-mcp-adapters >= 0.3's _handle_mcp_tool_error so
            # both MCP isError results and harden_mcp_tools transport
            # ToolExceptions surface as plain-text error ToolMessages.
            tool.handle_tool_error = True
            tool.handle_validation_error = True

    def get_agent(self):
        # max_steps is LLM turns (same unit as eval ``steps`` / ``llm_end``).
        # LangGraph recursion_limit counts graph nodes, so enforce the budget
        # here with an explicit model-call limit.
        # after_model hooks run in reverse order. Count a truncated turn
        # before the retry hook prompts the model again.
        middleware: list[AgentMiddleware] = [
            *self.hooks,
            TruncationRetryMiddleware(),
            ModelTurnBudget(self.max_steps),
        ]
        return create_agent(
            model=self.llm,
            system_prompt=self.prompt,
            tools=self.tools,
            name=self.name,
            middleware=middleware,
        )
