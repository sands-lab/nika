# Choose and run an agent

Run a troubleshooting agent against a link failure and compare its diagnosis with the known cause. A **harness** connects a model to the investigation loop and tools. Start with LangGraph (`byo.langgraph`) and your configured model.

## Run your first incident

Complete [installation](../operations/installation.md), [set up a sandbox runtime](../operations/agent-sandbox.md#set-up-the-runtime) and [configure your provider](../operations/configuration.md). Keep the printed session ID so you can find the run later.

```shell
uv run nika agent run -a byo.langgraph --problem dc_clos_s_link_down
```

NIKA creates the environment, injects the failure, runs the agent, evaluates the answer and closes the environment. For an interactive task picker, run [`uv run nika`](../operations/tui.md).

## Inspect results

Open your session in [Inspect](../operations/session-inspect.md) to follow the investigation in **Timeline** and compare the answer with the known cause in **Scores**.

```shell
uv run nika inspect
```

![NIKA Inspect showing an agent's tool calls and router output](../../assets/images/nika-inspect-timeline.png)

The run writes [root-cause metrics](../benchmarks/root-cause-evaluation.md) to `eval_metrics.json` in the session directory automatically. Use `uv run nika eval metrics --session_id <session_id>` only when you want to regrade and overwrite a closed session's saved metrics.

---

Use the example configurations below to switch harnesses or connect a self-hosted model.

## Available harnesses

Each harness links to its configuration. Check [provider support and limits](agent-reference.md) before switching.

### Agent frameworks

- [LangGraph](../../config/byo.langgraph.example.yaml) (`byo.langgraph`)
- [mcp-agent](../../config/byo.mcp_agent.example.yaml) (`byo.mcp_agent`)
- [AutoGen](../../config/byo.autogen.example.yaml) (`byo.autogen`)

### Coding agent CLIs and SDKs

For a Claude or ChatGPT subscription, complete the [subscription login](../operations/agent-sandbox.md#subscriptions) for your sandbox runtime first.

- [Codex CLI](../../config/cli.codex.example.yaml) (`cli.codex`)
- [Claude Code](../../config/cli.claude.example.yaml) (`cli.claude`)
- [OpenCode](../../config/cli.opencode.example.yaml) (`cli.opencode`, [Node.js 22+](../operations/agent-sandbox.md#set-up-the-runtime) on the NIKA host)
- [DeepSeek Harness](../../config/cli.dsh.example.yaml) (`cli.dsh`, [Node.js 22+](../operations/agent-sandbox.md#set-up-the-runtime) on the NIKA host)
- [Codex SDK](../../config/sdk.codex_sdk.example.yaml) (`sdk.codex_sdk`)
- [Claude Agent SDK](../../config/sdk.claude_sdk.example.yaml) (`sdk.claude_sdk`)

### Community and testing

- [SADE](community/sade.md) combines a structured troubleshooting workflow with a skill library. Read the [SADE paper](https://arxiv.org/abs/2605.04530).
- `mock` checks the pipeline without an LLM.
- `oracle` runs the reference diagnosis of each task. See [Oracle solver](../benchmarks/oracle-solver.md).

For your own investigation loop, [integrate a custom agent](custom-agents.md).

## Use a self-hosted model

Use `byo.langgraph` with `-p custom` and an OpenAI-compatible endpoint. The model must support tool calling.

### Ollama

Install [Ollama](https://docs.ollama.com/), start `ollama serve`, then run in another terminal.

```shell
ollama pull qwen2.5:7b
uv run nika agent run -a byo.langgraph -p custom -m qwen2.5:7b \
  --base-url http://localhost:11434/v1 --problem dc_clos_s_link_down
```

### vLLM

Install [vLLM](https://docs.vllm.ai/en/stable/) and start a tool-enabled server.

```shell
vllm serve Qwen/Qwen2.5-7B-Instruct \
  --host 127.0.0.1 --port 8000 \
  --enable-auto-tool-choice --tool-call-parser hermes
```

Run the task in another terminal.

```shell
uv run nika agent run -a byo.langgraph -p custom \
  -m Qwen/Qwen2.5-7B-Instruct \
  --base-url http://localhost:8000/v1 --problem dc_clos_s_link_down
```

Other models may need different [vLLM tool-calling settings](https://docs.vllm.ai/en/stable/features/tool_calling/). For authenticated endpoints, set `NIKA_CUSTOM_API_KEY` in `.env`. Local unauthenticated endpoints need no key.

To save these flags, use `agent.type`, `agent.provider`, `agent.model` and `agent.base_url` in [`config/nika.yaml`](../operations/configuration.md).

For sandboxed agents, NIKA forwards model requests to the endpoint from the NIKA host, so the endpoint must be reachable from the host. An endpoint on the host's `localhost` works. Claude-family agents also require an Anthropic-compatible API. See [endpoint compatibility](agent-reference.md#custom-endpoint-compatibility) before adapting these examples.
